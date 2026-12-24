"""Facts a model review cites: what code-intel established about each changed symbol, each with a stable id and a kind.

A model reviewing a change misses most cross-file bugs because it never opens the caller that breaks (the miss
analysis is in ADR 0097). So the review hands the model the places to open, and holds it to them:

- ``caller``: a call site of a changed symbol, to depth 2 (a caller of a caller follows a wrapper that passes the
  result or exception on), nearest first: depth 1 before depth 2, then sites outside the diff (the author did not
  look at them). A site a ``broken-call`` finding binds as failing is ``proof``.
- ``callee``: a call path up to three hops down, at the definition and a line showing its behavior.
- ``history`` (only when asked, :func:`history_facts`): a recent fix commit whose lines this change deletes. Peers (a
  guard most sibling functions have) are not facts: they were right too rarely (ADR 0097).
- ``test``: a test the selection finds for a changed symbol, and, with ``--run-tests``, what running it showed: a
  test that passed at the base and fails at the head is ``proof``; the same inputs giving a different result at the
  head is a fact, not a proof (an intended change changes results too).
- ``doc`` (only when asked, :func:`doc_facts`): a passage of the project's own docs (an ADR, a design note, the
  changelog, a guide) that names a changed symbol, and the docstring of each changed public function or class, read
  at the base: the intent the change is judged against, for design as well as bugs. They are their own block
  section with their own cap, so they never displace a caller.
- ``check`` (only with ``CODE_INTEL_REVIEW_CHECK_FACTS=1``, :func:`check_facts`): a finding of code-intel's own checks
  anchored on a line the change added or removed, with that line's code (a removed line's from the base). Without the
  switch such a finding reaches the model only as a flag; with it, it is also a fact the model sees with the others,
  right after the proofs.

An id names its place (``caller:shop/api.py:5``, ``test:tests/test_cart.py::test_total``, ``result:shop.cart.total``),
so the same change gives the same ids on every run and the grounding can check a cited id exists. ``proof`` is what
lets an issue be a blocker.
"""

from __future__ import annotations

import os
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from itertools import zip_longest
from pathlib import Path
from typing import Any

from code_intel.constants import EdgeType, NodeKind
from code_intel.review.callees import Callees, Route
from code_intel.review.checks import Context, Index, class_id_of, is_test_path, qual_of
from code_intel.review.model import ChangedSymbol, Finding, Report, unseen_note
from code_intel.review.snapshot import git

KINDS = ("caller", "callee", "test", "history", "doc", "check", "body")  # body: what the change did inside the changed code
MAX_CALLERS = 15  # per changed symbol: the review recipe opens the 15 nearest and says how many it did not
MAX_TESTS = 5  # per changed symbol, closest first
BLOCK_CAP = 40  # entries in a prompt's evidence block: more is context the model reads instead of the change
CODE_ENTRIES = 12  # of those, the ones shown with their code; the rest are one line each
CODE_BUDGET = 12_000  # total graph characters, including citations and instructions
SNIPPET_LINES = 8  # either side of a call: enough to see what the caller does with the result
DOC_ENTRIES = 5  # passages in the block's docs section: the stated intent, not a second reading list
DOC_BUDGET = 4_000  # characters of passages, apart from the code budget, so docs never push a caller out


def check_facts_on() -> bool:
    """``CODE_INTEL_REVIEW_CHECK_FACTS=1``: every check finding on a changed line is also a fact (:func:`check_facts`)
    and an issue the review JSON stores (``check_issues``). Off by default."""
    return os.environ.get("CODE_INTEL_REVIEW_CHECK_FACTS") == "1"


@dataclass(frozen=True)
class Fact:
    id: str
    kind: str  # one of KINDS
    symbol: str  # the changed symbol this is about
    path: str
    line: int | None
    text: str  # the code at path:line, or what the test run showed
    fact: str  # what code-intel established, in a few words
    proof: bool = False
    passage: tuple[tuple[int, str], ...] = ()  # (line, text) of a doc passage: shown under the fact, not re-read
    route: Route | None = None

    def to_dict(self) -> dict[str, Any]:
        """The JSON form; ``passage`` only on the facts that have one, so the other kinds keep their shape."""
        return {k: v for k, v in asdict(self).items() if k not in {"passage", "route"} or v}


def changed_symbol_facts(ctx: Context, changed: list[ChangedSymbol], findings: list[Finding]) -> list[Fact]:
    """Callers, downstream behavior and tests for changed head symbols. Keep the strongest route to a shared site."""
    broken = {(e.path, e.line) for f in findings if f.rule == "broken-call" for e in f.evidence}
    out: dict[str, Fact] = {}
    callees = Callees(ctx)
    for c in changed:
        sid = ctx.renamed.get(c.id, ctx.moved.get(c.id, c.id))
        node = ctx.hix.symbols.get(sid)
        if node is None or ctx.hix.is_test(node):
            continue  # removed symbols: removed-still-referenced already lists what still uses them
        for fact in [*caller_facts(ctx, sid, broken), *_callee_facts(callees, sid), *test_facts(ctx.hix, sid)]:
            # A shared target reached indirectly first can be another changed symbol's direct dependency.
            if fact.id not in out or _tier(fact) < _tier(out[fact.id]):
                out[fact.id] = fact
    return list(out.values())


def caller_facts(ctx: Context, sid: str, broken: set[tuple[str, int | None]], limit: int = MAX_CALLERS) -> list[Fact]:
    """The *limit* nearest call sites of *sid* to depth 2: depth 1 first, then outside the diff, then by place."""
    sites = {}
    for depth, via, path, line in _call_sites(ctx.hix, called_as(ctx.hix, sid)):
        sites.setdefault((path, line), (depth, ctx.in_diff(path, line), via))
    ranked = sorted(sites.items(), key=lambda s: (s[1][0], s[1][1], s[0][0], s[0][1] or 0))
    return [
        _caller(ctx, sid, path, line, depth, in_diff, via, (path, line) in broken) for (path, line), (depth, in_diff, via) in ranked[:limit]
    ]


def called_as(ix: Index, sid: str) -> str:
    """The node calls of *sid* land on: a constructor is called through its class (``Cart(...)``), not by name."""
    node = ix.symbols.get(sid)
    return (class_id_of(node) or sid) if node is not None and node.name == "__init__" else sid


def _call_sites(ix: Index, sid: str) -> Iterator[tuple[int, str, str, int | None]]:
    """(depth, the symbol called, path, line) for each call of *sid* and of each of its callers, outside test code
    (tests are ``test`` facts)."""
    callers = []
    for e in _code_callers(ix, sid):
        callers.append(e.source_id)
        yield 1, sid, ix.file_of(e.source_id), (e.metadata or {}).get("call_line")
    for mid in dict.fromkeys(callers):
        for e in _code_callers(ix, mid):
            if e.source_id != sid:
                yield 2, mid, ix.file_of(e.source_id), (e.metadata or {}).get("call_line")


def _code_callers(ix: Index, sid: str) -> list:
    return [e for e in ix.callers(sid) if not is_test_path(ix.file_of(e.source_id)) and not ix.is_test(ix.symbols.get(e.source_id))]


def _caller(ctx: Context, sid: str, path: str, line: int | None, depth: int, in_diff: bool, via: str, broken: bool) -> Fact:
    hop = "1 hop" if depth == 1 else f"2 hops, through {qual_of(via)}"
    where = "in the diff" if in_diff else "outside the diff"
    fact = f"caller, {hop}, {where}" + ("; this call no longer binds (TypeError)" if broken else "")
    text = ctx.head.line(path, line).strip()[:200] if line else ""
    return Fact(f"caller:{path}:{line}", "caller", sid, path, line, text, fact, proof=broken)


def callee_facts(ctx: Context, sid: str, limit: int | None = None) -> list[Fact]:
    """Cross-file definitions first, with the calling lines and a concrete operation for each path."""
    return sorted(_callee_facts(Callees(ctx), sid), key=_tier)[:limit]


def _callee_facts(callees: Callees, sid: str) -> Iterator[Fact]:
    for node, route in callees.routes(sid):
        depth = len(route.calls)
        hop = "1 hop" if depth == 1 else f"{depth} hops, through {qual_of(route.calls[-1][0])}"
        text = callees.ctx.head.line(node.file_path, node.start_line).strip()[:200]
        key = f"callee:{node.file_path}:{node.start_line}"
        yield Fact(key, "callee", sid, node.file_path, node.start_line, text, f"callee, {hop}", route=route)


def test_facts(ix: Index, sid: str, limit: int = MAX_TESTS) -> list[Fact]:
    """The tests code-intel's selection finds for *sid*, closest first: the ones that pin its current contract."""
    out = []
    for hit in sorted(ix.selected_tests(sid), key=lambda h: (*h.rank(), h.node_id))[:limit]:
        hops = f"{hit.depth} hop(s)" if hit.depth is not None else hit.reason
        out.append(
            Fact(f"test:{hit.node_id}", "test", sid, hit.node.file_path, hit.node.start_line, "", f"selected test, reaches it: {hops}")
        )
    return out


def merge(facts: list[Fact], more: list[Fact]) -> list[Fact]:
    """*facts* with *more* added; a fact of *more* replaces one with its id (a test that ran says more than its
    selection did)."""
    return list({f.id: f for f in [*facts, *more]}.values())


_KIND_TIER = {"check": (0, 1, 0), "history": (3, 0, 0)}  # a fact with no route that is not a caller: the rest are 5


def _tier(f: Fact) -> tuple[int, int, int]:
    """A definition outside the diff needs context even when it lives in the changed file. A check on a changed line
    comes right after the proofs."""
    if f.proof:
        return 0, 0, 0
    if f.route:
        depth = len(f.route.calls)
        effect = f.route.behavior.priority if f.route.behavior else 6
        if f.route.definition_in_diff:
            return 6, depth, effect
        if depth == 1:
            return 1, int(f.path == f.symbol.rsplit(":", 2)[0]), effect
        return (2 if effect <= 2 else 5), depth, effect
    if f.kind == "caller":
        return (4 if ", 2 hops" in f.fact else 1), 0, 0
    return _KIND_TIER.get(f.kind, (5, 0, 0))


def _block_order(facts: list[Fact]) -> list[Fact]:
    """Share both citation and excerpt slots between direct callees and callers after proofs."""
    proofs, callers, callees, rest = [], [], [], []
    for fact in sorted(facts, key=_tier):
        tier = _tier(fact)[0]
        if tier == 0:
            proofs.append(fact)
        elif tier == 1:
            (callers if fact.kind == "caller" else callees).append(fact)
        else:
            rest.append(fact)
    direct = [fact for pair in zip_longest(callees, callers) for fact in pair if fact is not None]
    return [*proofs, *direct, *rest]


def evidence_block(
    report: Report, cap: int = BLOCK_CAP, code_entries: int = CODE_ENTRIES, budget: int = CODE_BUDGET, *, tools: bool = True
) -> str:
    """The report's facts as a prompt block: the facts ranked and capped at *cap*
    entries, the first *code_entries* callers and callees with their code (within *budget* characters), and the
    instruction that makes the model use them. *tools*: the model can open files (an agent), or it has only this
    prompt (one model call), and is then told to judge from the code shown. Doc facts follow in their own section
    (:func:`docs_section`); without them the block is what it was before docs existed."""
    docs = docs_section(report)
    graph = _graph_section(report, cap, code_entries, budget, tools)
    body = body_section(report)
    graph = "\n".join([graph, "", *body]) if body else graph  # after the graph section, whose heading a prompt titles
    return "\n".join([graph, "", *docs, "", DOC_RULE]) if docs else graph


def _heading(shown: int, total: int) -> str:
    return (
        f"CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (code-intel; {shown} of {total} "
        "entries, proofs and direct calls first; PROOF = code-intel proved it):"
    )


def _warnings(report: Report) -> list[str]:
    return [*(f"CODE-INTEL COULD NOT SEE: {p[:300]}" for p in report.problems), *map(unseen_note, report.not_in_graph), *_unknown(report)]


def _graph_section(report: Report, cap: int, code_entries: int, budget: int, tools: bool) -> str:
    layout = block_layout(report, code_entries, budget, cap=cap)
    shown = [p for p in layout if not p.dropped]
    unknown = _warnings(report)
    lines = [_heading(len(shown), len(layout))]
    for placed in shown:
        lines += [*as_lines([placed.fact]), *placed.code]
    lines.extend(["", RULE if tools else RULE_NO_TOOLS])
    room = CODE_BUDGET - len("\n".join(lines))
    for warning in unknown:
        if len(warning) + 1 > room:
            break
        lines.insert(len(lines) - 2, warning)
        room -= len(warning) + 1
    text = "\n".join(lines)
    if not shown and not unknown:
        text = _NOTHING if report.changed else _NO_SYMBOLS
    report.stats["prefetch"] = _coverage(layout, shown, len(text))
    return text


def _coverage(layout: list[Placed], shown: list[Placed], chars: int) -> dict[str, Any]:
    return {
        "available": len(layout),
        "shown": len(shown),
        "dropped": dict(Counter(p.dropped for p in layout if p.dropped)),
        "callee_hops_available": dict(Counter(str(len(p.fact.route.calls)) for p in layout if p.fact.route)),
        "callee_hops_shown": dict(Counter(str(len(p.fact.route.calls)) for p in shown if p.fact.route)),
        "chars": chars,
    }


def docs_section(report: Report, entries: int = DOC_ENTRIES, budget: int = DOC_BUDGET) -> list[str]:
    """The doc facts as a block section, best-ranked first, at most *entries* passages within *budget* characters;
    [] when the report has none."""
    docs = [f for f in report.facts if f.kind == "doc"]
    out: list[str] = []
    for fact in docs[:entries]:
        entry = [*as_lines([fact]), *_code(report.context, fact)]
        if sum(len(x) for x in entry) > budget:
            break
        budget -= sum(len(x) for x in entry)
        out += entry
    head = (
        f"PROJECT DOCS ON THE CHANGED CODE (the project's own docs and docstrings, read at the base: what it says the "
        f"code is for; {sum(x.startswith('[') for x in out)} of {len(docs)} passages):"
    )
    return [head, *out] if out else []


def _graph_facts(report: Report) -> list[Fact]:
    return [f for f in report.facts if f.kind not in ("doc", "body")]


def body_section(report: Report) -> list[str]:
    """Every body fact (never capped: one line each), in line order; [] when the report has none."""
    body = sorted((f for f in report.facts if f.kind == "body"), key=lambda f: (f.path, f.line or 0))
    if not body:
        return []
    head = (
        f"INSIDE THE CHANGED CODE (code-intel, base vs head; {len(body)} fact(s): what the change did and what "
        "can break; confirm or refute each against the diff):"
    )
    return [head, *as_lines(body)]


@dataclass(frozen=True)
class Placed:
    """Where a fact sits in the evidence block: its rank (0 first), reason if omitted and the code
    shown with it (none past the code entries or the code budget)."""

    fact: Fact
    rank: int
    code: tuple[str, ...] = ()
    dropped: str = ""


def _cost(lines: Sequence[str]) -> int:
    return sum(len(line) + 1 for line in lines)


def block_layout(report: Report, code_entries: int = CODE_ENTRIES, budget: int = CODE_BUDGET, *, cap: int = BLOCK_CAP) -> list[Placed]:
    """Spend the graph budget on whole citations first, then optional numbered context within *budget*."""
    facts = _block_order(_graph_facts(report))
    room = CODE_BUDGET - len(_heading(len(facts), len(facts))) - max(len(RULE), len(RULE_NO_TOOLS)) - 2
    placements: list[Placed] = []
    shown = 0
    for rank, fact in enumerate(facts):
        cost = _cost(as_lines([fact]))
        if shown >= cap:
            placements.append(Placed(fact, rank, dropped="entry_cap"))
        elif cost > room:
            placements.append(Placed(fact, rank, dropped="character_budget"))
        else:
            room -= cost
            shown += 1
            placements.append(Placed(fact, rank))
    budget = min(budget, room - _cost(_warnings(report)))
    for i, placed in enumerate(placements[:code_entries]):
        if placed.dropped or budget <= 0:
            continue
        code = _code(report.context, placed.fact)
        cost = _cost(code)
        if cost <= budget:
            placements[i] = Placed(placed.fact, placed.rank, tuple(code))
            budget -= cost
    return placements


RULE = (
    "For each listed caller, check it still holds under the new behaviour; open the file if needed. "
    "Follow the callee chain to check changed inputs against the cited operations. Cite an entry by "
    "its [id] when an issue rests on it."
)
RULE_NO_TOOLS = (
    "For each listed caller, check from the code shown here whether it still holds under the new behaviour. "
    "Follow the callee chain to check changed inputs against the cited operations. Cite an entry by its [id] when an issue rests on it."
)
DOC_RULE = (
    "Where a passage says how the changed code is meant to work, judge the change against it, its design as well as "
    "its behaviour. Cite the passage by its [id] when an issue rests on it."
)


_NOTHING = "CODE OUTSIDE THE DIFF: code-intel finds no caller, callee or test of the changed code."
_NO_SYMBOLS = (
    "CODE OUTSIDE THE DIFF: the change touches no function or class code-intel indexes (text, docs, config or tests "
    "only), so the graph has nothing to say about it; review the diff on its own."
)


def cited_code(report: Report, ids: list[str]) -> str:
    """The code behind the fact ids a finding cites, for a verifier that must judge the finding on what it rests on:
    each cited caller or callee with its code, each cited test or result as its line. An id the report does not have
    is said to be unknown, so the verifier does not read a missing citation as support."""
    by_id = {f.id: f for f in report.facts}
    out: list[str] = []
    for i in dict.fromkeys(ids):
        fact = by_id.get(i)
        out += [*as_lines([fact]), *_code(report.context, fact)] if fact else [f"[{i}] not a code-intel fact of this change"]
    return "\n".join(out)


def _code(ctx: Context | None, f: Fact) -> list[str]:
    """Mark the call, the selected operation in the callee, or the definition if no operation is known."""
    if f.passage:
        return _numbered(f.passage, f.line)
    if ctx is None or not f.line or f.kind == "test":
        return []
    src = ctx.head.lines(f.path)
    if f.route and f.route.behavior:
        mark = min(len(src), f.route.behavior.line)
        lo = max(f.line, mark - SNIPPET_LINES)
        return _numbered(list(enumerate(src[lo - 1 : mark], lo)), mark)
    lo = f.line - SNIPPET_LINES if f.kind == "caller" else f.line
    start = max(1, lo)
    return _numbered(list(enumerate(src[start - 1 : f.line + SNIPPET_LINES], start)), f.line)


def _numbered(lines: Sequence[tuple[int, str]], mark: int | None) -> list[str]:
    return [f"    {'>' if n == mark else ' '}{n:>6} | {text}"[:240] for n, text in lines]


def _unknown(report: Report, limit: int = 10) -> list[str]:
    """A changed function with no caller or no test in the graph: say the graph cannot tell, never "none". Route
    handlers, CLI commands, tasks and callbacks are called by a framework, by name or through a wrapper the graph may
    not resolve, and a model told "no caller, no test" treats a covered entry point as dead and untested."""
    ctx = report.context
    out = []
    for c in report.changed:
        node = ctx.hix.symbols.get(c.id) if ctx is not None else None
        if ctx is None or node is None or ctx.hix.is_test(node) or node.kind not in (NodeKind.FUNCTION, NodeKind.METHOD):
            continue
        missing = [
            w
            for w, gone in (
                ("no caller", not _code_callers(ctx.hix, called_as(ctx.hix, c.id))),
                ("no selected test", not ctx.hix.selected_tests(c.id)),
            )
            if gone
        ]
        if missing:
            out.append(
                f"UNKNOWN FROM THE GRAPH: {c.path}:{c.line} {c.name} has {' and '.join(missing)} in the graph. An "
                f"entry point (route handler, CLI command, task, callback) or code called by name has callers and "
                f"tests the graph cannot see: treat them as unknown, not as none."
            )
    return out[:limit] + ([f"UNKNOWN FROM THE GRAPH: {len(out) - limit} more changed function(s) like these."] if len(out) > limit else [])


RECENT_DAYS = 365  # a fix older than this before the base is settled code, not a fix the change may undo
MAX_HISTORY = 5


def history_facts(repo: Path, report: Report, days: int = RECENT_DAYS) -> list[Fact]:
    """Recent fix commits whose lines this change deletes, most lines first: a deleted guard or special case is often
    the fix coming undone. Blame runs on the base and looks past formatting commits (``why_of_lines``); a commit
    counts as a fix by its subject (fix words, an issue reference) and when it is at most *days* older than the base."""
    ctx = report.context
    if ctx is None:
        return []
    from code_intel.review.describe import _REASON, _REF, why_of_lines

    base_time = int(str(git(repo, "show", "-s", "--format=%ct", report.base_sha)).strip() or 0)
    found: dict[str, tuple[int, Fact]] = {}
    for path, lines in ctx.removed_by_file.items():
        for r in why_of_lines(repo, report.base_sha, path, sorted(lines)):
            age = (base_time - int(str(git(repo, "show", "-s", "--format=%ct", r.sha)).strip() or 0)) // 86400
            if r.mechanical or not (_REASON.search(r.subject) or _REF.search(r.subject)) or not 0 <= age <= days:
                continue
            at_path, at_line = _head_anchor(ctx, path, min(r.lines))
            fact = Fact(
                f"fix:{r.sha[:12]}",
                "history",
                "",
                at_path,
                at_line,
                r.subject[:200],
                f"a fix commit {age} day(s) before the base; this change deletes {len(r.lines)} of its lines",
            )
            if len(r.lines) > found.get(fact.id, (0, fact))[0]:
                found[fact.id] = (len(r.lines), fact)
    return [f for _, f in sorted(found.values(), key=lambda x: -x[0])][:MAX_HISTORY]


def _head_anchor(ctx: Context, path: str, base_line: int) -> tuple[str, int | None]:
    """Where a deleted base line was, at the head: the start of its hunk (the line after a pure deletion)."""
    fd = ctx.diff.by_old().get(path)
    hunk = fd.hunk_for_old(base_line) if fd is not None else None
    if fd is None or hunk is None or fd.new_path is None:
        return path, None
    return fd.new_path, hunk.new_start + (hunk.new_len == 0)


def as_lines(facts: list[Fact]) -> list[str]:
    """One line per fact, the id first, for a model prompt: ``[caller:a.py:5] caller, 1 hop, outside the diff: x()``."""
    rows = []
    for f in facts:
        text = f.route.describe(f.path) if f.route else f.text
        rows.append(f"[{f.id}] {f.fact}" + (" (PROOF)" if f.proof else "") + (f": {text}" if text else ""))
    return rows


def on_changed_lines(ctx: Context | None, findings: list[Finding]) -> list[Finding]:
    """code-intel's own check findings (source ``graph``) anchored on a line the change added (a head line) or
    removed (side LEFT, a base line), in the order given."""
    if ctx is None:
        return []
    out = []
    for f in findings:
        lines = (ctx.removed_by_file if f.side == "LEFT" else ctx.added_by_file).get(f.path, set())
        if f.source == "graph" and f.line in lines:
            out.append(f)
    return out


def check_facts(ctx: Context | None, findings: list[Finding]) -> list[Fact]:
    """Each check finding on a changed line (:func:`on_changed_lines`) as a ``check`` fact: its rule and title, the
    code of its line, and (for a removed line) the base's lines around it, since the head's numbers name other code.
    A proven rule's finding is a proof."""
    from code_intel.review.issues import PROVEN_RULES  # issues builds on this module

    out: dict[str, Fact] = {}
    for f in on_changed_lines(ctx, findings):
        assert ctx is not None and f.line is not None
        base = f.side == "LEFT"
        lines = (ctx.base if base else ctx.head).lines(f.path)
        near = range(max(1, f.line - SNIPPET_LINES), min(len(lines), f.line + SNIPPET_LINES) + 1)
        text = lines[f.line - 1].strip()[:200] if f.line <= len(lines) else ""
        where = " (a line the change removed, base numbering)" if base else ""
        fact = Fact(
            f"check:{f.rule}:{f.path}:{f.line}" + (":base" if base else ""),
            "check",
            f.symbol or f.path,
            f.path,
            f.line,
            text,
            f"code-intel's {f.rule} check{where}: {f.title}",
            proof=f.rule in PROVEN_RULES,
            passage=tuple((n, lines[n - 1]) for n in near) if base else (),
        )
        out.setdefault(fact.id, fact)
    return list(out.values())


def in_symbol_on() -> bool:
    """Whether the review adds facts about what the change did inside the code it edits
    (``CODE_INTEL_REVIEW_IN_SYMBOL=1``). Off by default until measured: golds gained without noise on clean PRs."""
    return os.environ.get("CODE_INTEL_REVIEW_IN_SYMBOL") == "1"


def module_facts_on() -> bool:
    """Whether the review adds facts about module statements: what runs, is bound or is imported at import time
    (``CODE_INTEL_REVIEW_MODULE_FACTS=1``; ``body_facts.MODULE_KINDS``). Off by default until measured."""
    return os.environ.get("CODE_INTEL_REVIEW_MODULE_FACTS") == "1"


def in_symbol(ctx: Context) -> tuple[list[Fact], list[Finding]]:
    """:mod:`code_intel.review.body_facts` for each changed Python file (tests left out), as ``body`` facts for the
    evidence block and as ``in-symbol-<kind>`` findings (info) for the review's flags and stored findings. Each kind
    has its switch: :func:`in_symbol_on` for the changed code's own body, :func:`module_facts_on` for module
    statements (stated with the files that read them); nothing is computed while both are off."""
    on_body, on_module = in_symbol_on(), module_facts_on()
    if not (on_body or on_module):
        return [], []
    from code_intel.review.body_facts import MODULE_KINDS, body_facts

    facts: list[Fact] = []
    findings: list[Finding] = []
    for fd, base, head in _changed_python(ctx):
        by_qual = {qual_of(n.id): n.id for n in ctx.hix.by_file.get(fd.new_path, [])}
        for b in body_facts(fd.new_path, base, "\n".join(head)):
            if not (on_module if b.kind in MODULE_KINDS else on_body):
                continue
            readers = _readers(ctx, b.path, b.name) if b.kind in MODULE_KINDS else None
            fact, finding = _in_symbol_entry(ctx, fd.old_path, head, by_qual.get(b.symbol, f"{b.path}:{b.symbol}"), b, readers)
            facts.append(fact)
            findings.append(finding)
    return facts, findings


def _changed_python(ctx: Context) -> Iterator[tuple[Any, str | None, list[str]]]:
    """Each changed non-test ``.py`` file with its base text (None when new) and its head lines."""
    for fd in ctx.diff.files:
        if fd.new_path and ctx.head.is_python(fd.new_path) and not is_test_path(fd.new_path):
            yield fd, ("\n".join(ctx.base.lines(fd.old_path)) if fd.old_path else None), ctx.head.lines(fd.new_path)


def _readers(ctx: Context, path: str, name: str) -> list[str]:
    """Other files that import *path*: those importing *name* from it when the graph has that symbol, else any."""
    ix = ctx.hix

    def importers(ids: list[str]) -> list[str]:
        files = {ix.file_of(e.source_id) for i in ids for e in ix.incoming.get(i, []) if e.type == EdgeType.IMPORTS}
        return sorted(files - {path})

    own = [i for i in ix.incoming if i.startswith(f"{path}:")]  # the file and every node in it: constants too
    named = [i for i in own if name and i[len(path) + 1 :].split(":", 1)[0] == name]
    return importers(named) or importers(own)


def _in_symbol_entry(
    ctx: Context, old_path: str | None, head: list[str], sid: str, b: Any, readers: list[str] | None = None
) -> tuple[Fact, Finding]:
    """One body fact as a ``body`` Fact and an ``in-symbol-<kind>`` Finding, with the base line for a removed guard and,
    for a module statement, the files that read it (*readers*)."""
    from code_intel.review.model import Evidence

    kind = b.kind.replace("_", " ")
    code = _line_text(head, b.line)
    read = _read_by(readers)
    fact = Fact(f"body:{b.path}:{b.line}:{b.kind}", "body", sid, b.path, b.line, code, f"{kind}: {b.what}{read}; can break: {b.risk}")
    evidence = [Evidence(b.path, b.line, b.what, code, "RIGHT", f"in-symbol {kind}", ctx.in_diff(b.path, b.line))]
    if b.base_line and old_path:
        old = _line_text(ctx.base.lines(old_path), b.base_line)
        evidence.append(Evidence(old_path, b.base_line, "the base code", old, "LEFT", f"in-symbol {kind}", True))
    finding = Finding(
        rule=f"in-symbol-{b.kind.replace('_', '-')}",
        severity="info",
        confidence=0.5,
        title=f"{kind} in {b.symbol}: {b.what}"[:300],
        message=f"What can break: {b.risk}.{read}",
        path=b.path,
        line=b.line,
        symbol=sid,
        evidence=evidence,
        tags=["in-symbol", b.kind],
    )
    return fact, finding


def _read_by(readers: list[str] | None) -> str:
    """``; read by 3 files: a.py, b.py, c.py`` (five named at most), ``; no other file imports it``, or '' (not asked)."""
    if readers is None:
        return ""
    if not readers:
        return "; no other file imports it"
    more = f" and {len(readers) - 5} more" if len(readers) > 5 else ""
    return f"; read by {len(readers)} file(s): {', '.join(readers[:5])}{more}"


def _line_text(lines: list[str], line: int) -> str:
    return lines[line - 1].strip() if 0 < line <= len(lines) else ""
