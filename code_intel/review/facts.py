"""Facts a model review cites: what code-intel established about each changed symbol, each with a stable id and a kind.

A model reviewing a change misses most cross-file bugs because it never opens the caller that breaks (an agent miss
analysis on a private set of Python PRs: the gold file was never opened in 76 of 85 cross-file misses). So the review
hands the model the places to open, and holds it to them:

- ``caller``: a call site of a changed symbol, to depth 2 (a caller of a caller follows a wrapper that passes the
  result or exception on), nearest first: depth 1 before depth 2, then sites outside the diff (the author did not
  look at them). A site a ``broken-call`` finding binds as failing is ``proof``.
- ``callee``: a function a changed symbol calls, to depth 2, at its definition: what the changed lines rely on.
- ``history`` (only when asked, :func:`history_facts`): a recent fix commit whose lines this change deletes; on 60
  click bug-introducing commits its findings were right 4 times in 36. Peers (a guard most sibling functions have)
  were right 0 times in 7 there, so they are not facts.
- ``test``: a test the selection finds for a changed symbol, and, with ``--run-tests``, what running it showed: a
  test that passed at the base and fails at the head is ``proof``; the same inputs giving a different result at the
  head is a fact, not a proof (an intended change changes results too).
- ``doc`` (only when asked, :func:`doc_facts`): a passage of the project's own docs (an ADR, a design note, the
  changelog, a guide) that names a changed symbol, and the docstring of each changed public function or class, read
  at the base: the intent the change is judged against, for design as well as bugs. They are their own block
  section with their own cap, so they never displace a caller.

An id names its place (``caller:shop/api.py:5``, ``test:tests/test_cart.py::test_total``, ``result:shop.cart.total``),
so the same change gives the same ids on every run and the grounding can check a cited id exists. ``proof`` is what
lets an issue be a blocker.
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from code_intel.constants import EdgeType, NodeKind
from code_intel.review.checks import Context, Index, class_id_of, is_test_path, qual_of
from code_intel.review.model import ChangedSymbol, Finding, Report
from code_intel.review.snapshot import git

KINDS = ("caller", "callee", "test", "history", "doc")
MAX_CALLERS = 15  # per changed symbol: the review recipe opens the 15 nearest and says how many it did not
MAX_TESTS = 5  # per changed symbol, closest first
MAX_CALLEES = 10  # per changed symbol: what the changed code relies on, for judging its own lines
BLOCK_CAP = 40  # entries in a prompt's evidence block: more is context the model reads instead of the change
CODE_ENTRIES = 12  # of those, the ones shown with their code; the rest are one line each
CODE_BUDGET = 12_000  # characters of code in the block, so the diff stays the bulk of what the model reads
SNIPPET_LINES = 8  # either side of a call: enough to see what the caller does with the result
DOC_ENTRIES = 5  # passages in the block's docs section: the stated intent, not a second reading list
DOC_BUDGET = 4_000  # characters of passages, apart from the code budget, so docs never push a caller out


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

    def to_dict(self) -> dict[str, Any]:
        """The JSON form; ``passage`` only on the facts that have one, so the other kinds keep their shape."""
        return {k: v for k, v in asdict(self).items() if k != "passage" or v}


def changed_symbol_facts(ctx: Context, changed: list[ChangedSymbol], findings: list[Finding]) -> list[Fact]:
    """Callers to depth 2 and selected tests for every changed symbol the head still has, ids unique (a site two
    changed symbols share is listed once, for the first)."""
    broken = {(e.path, e.line) for f in findings if f.rule == "broken-call" for e in f.evidence}
    out: dict[str, Fact] = {}
    for c in changed:
        node = ctx.hix.symbols.get(c.id)
        if node is None or ctx.hix.is_test(node):
            continue  # removed symbols: removed-still-referenced already lists what still uses them
        for fact in [*caller_facts(ctx, c.id, broken), *callee_facts(ctx, c.id), *test_facts(ctx.hix, c.id)]:
            out.setdefault(fact.id, fact)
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


def callee_facts(ctx: Context, sid: str, limit: int = MAX_CALLEES) -> list[Fact]:
    """The functions *sid* calls, to depth 2, outside test code, at their definitions: depth 1 first."""
    ix, seen, out = ctx.hix, {sid}, []
    level = [(sid, "")]
    for depth in (1, 2):
        nxt = []
        for src, _via in level:
            for e in ix.outgoing.get(src, []):
                node = ix.symbols.get(e.target_id)
                if e.type != EdgeType.CALLS or node is None or e.target_id in seen or ix.is_test(node):
                    continue  # unresolved or external targets have no definition to show
                seen.add(e.target_id)
                nxt.append((e.target_id, src))
                hop = "1 hop" if depth == 1 else f"2 hops, through {qual_of(src)}"
                text = ctx.head.line(node.file_path, node.start_line).strip()[:200]
                out.append(
                    Fact(
                        f"callee:{node.file_path}:{node.start_line}", "callee", sid, node.file_path, node.start_line, text, f"callee, {hop}"
                    )
                )
        level = nxt
    return out[:limit]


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


def _tier(f: Fact) -> int:
    """Prompt order: proofs, direct callers, direct callees, second-hop callers, tests, second-hop callees. Tests come
    after the callers: the selection reaches some through many hops, and a caller that breaks is the likelier miss."""
    near = ", 2 hops" not in f.fact
    order = {("caller", True): 1, ("history", True): 1, ("callee", True): 2, ("caller", False): 3, ("test", True): 4, ("callee", False): 5}
    return 0 if f.proof else order.get((f.kind, near), 4)


def evidence_block(
    report: Report, cap: int = BLOCK_CAP, code_entries: int = CODE_ENTRIES, budget: int = CODE_BUDGET, *, tools: bool = True
) -> str:
    """The report's facts as a prompt block: what the graph cannot know first, then the facts ranked and capped at *cap*
    entries, the first *code_entries* callers and callees with their code (within *budget* characters), and the
    instruction that makes the model use them. *tools*: the model can open files (an agent), or it has only this
    prompt (one model call), and is then told to judge from the code shown. Doc facts follow in their own section
    (:func:`docs_section`); without them the block is what it was before docs existed."""
    docs = docs_section(report)
    graph = _graph_section(report, cap, code_entries, budget, tools)
    return "\n".join([graph, "", *docs, "", DOC_RULE]) if docs else graph


def _graph_section(report: Report, cap: int, code_entries: int, budget: int, tools: bool) -> str:
    shown = [p for p in block_layout(report, code_entries, budget) if p.rank < cap]
    unknown = [*(f"CODE-INTEL COULD NOT SEE: {p[:300]}" for p in report.problems), *_unknown(report)]
    if not shown and not unknown:
        return _NOTHING if report.changed else _NO_SYMBOLS
    lines = [
        f"CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (code-intel; {len(shown)} of {len(_graph_facts(report))} "
        f"entries, nearest first; PROOF = code-intel proved it):",
        *unknown,
    ]
    for placed in shown:
        lines += [*as_lines([placed.fact]), *placed.code]
    return "\n".join([*lines, "", RULE if tools else RULE_NO_TOOLS])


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
    return [f for f in report.facts if f.kind != "doc"]


@dataclass(frozen=True)
class Placed:
    """Where a fact sits in the evidence block: its rank (0 first; the block shows ranks below its cap) and the code
    shown with it (none past the code entries or the code budget)."""

    fact: Fact
    rank: int
    code: tuple[str, ...] = ()


def block_layout(report: Report, code_entries: int = CODE_ENTRIES, budget: int = CODE_BUDGET) -> list[Placed]:
    """Every fact of *report* in block order, with the code the block shows for it: the one place that decides what
    the model sees, for the block and for an analysis of what a missed bug needed."""
    out = []
    for rank, fact in enumerate(sorted(_graph_facts(report), key=_tier)):  # stable: within a tier, the order found
        code = _code(report.context, fact) if rank < code_entries else []
        spend = sum(len(c) for c in code)
        out.append(Placed(fact, rank, tuple(code) if spend <= budget else ()))
        budget -= spend if spend <= budget else 0
    return out


RULE = (
    "For each listed caller, check it still holds under the new behaviour; open the file if needed. Cite an entry by "
    "its [id] when an issue rests on it."
)
RULE_NO_TOOLS = (
    "For each listed caller, check from the code shown here whether it still holds under the new behaviour. Cite an "
    "entry by its [id] when an issue rests on it."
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
    """A doc fact's passage; a caller's code SNIPPET_LINES either side of the call, or a callee's definition and the
    lines after it."""
    if f.passage:
        return _numbered(f.passage, f.line)
    if ctx is None or not f.line or f.kind == "test":
        return []
    src = ctx.head.lines(f.path)
    lo = f.line - SNIPPET_LINES if f.kind == "caller" else f.line
    return _numbered([(n, src[n - 1]) for n in range(max(1, lo), min(len(src), f.line + SNIPPET_LINES) + 1)], f.line)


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
    return [f"[{f.id}] {f.fact}" + (" (PROOF)" if f.proof else "") + (f": {f.text}" if f.text else "") for f in facts]
