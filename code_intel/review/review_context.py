"""Everything code-intel raises about a change, with the code behind each flag, in one fast call.

A model reviewing a change should not have to know which code-intel tool to ask, or ask at all: this call hands it
every FLAG code-intel's checks raise (a contract a caller still relies on, a field constructions now miss, an async
contract, an exception callers do not catch, a config key, a repo rule, design drift, ...), each with its PROOF (the
sites the check found, with the code) and its CONTEXT (the code around those sites, the flagged symbol's definition,
its callers outside the change), ranked and fitted to a token budget. What does not fit is counted, never dropped: a
flag's ``more`` names the drill-down calls (callers, references, impact, the next page of this call) that show it.

It runs no model. On warm graphs it costs the checks plus reading lines from the snapshots already in memory. The JSON
schema is :data:`SCHEMA`; :func:`markdown` renders the same content for a prompt.
"""

from __future__ import annotations

import importlib
import re
import time
import weakref
from collections.abc import Callable, Iterable
from typing import Any

from code_intel.advanced.budget import estimate_tokens
from code_intel.review.body_facts import KINDS as BODY_KINDS
from code_intel.review.checks import qual_of, span
from code_intel.review.model import Finding, Report, unseen_note
from code_intel.review.pack import DESIGN_RULES
from code_intel.review.whole import fence_for

SCHEMA = "code-intel.review-context/1"
DEFAULT_TOKENS = 12_000
SITE_LINES = 6  # lines either side of a proof site
DEF_LINES = 30  # lines of the flagged symbol's definition
CALLERS = 5  # callers outside the change shown per flag, nearest first
PAGE = 8  # context items per flag page

#: the kind a rule's flag belongs to, so a model reads flags by what they are about
KINDS = {
    "broken-call": "signature",
    "removed-still-referenced": "signature",
    "member-became-value": "signature",
    "public-api-break": "signature",
    "override-drift": "signature",
    "contract-change": "contract",
    "unchecked-none": "none",
    "required-field": "field",
    "field-contract": "field",
    "async-contract": "async",
    "blocking-in-async": "async",
    "swallowed-exception": "exception",
    "exception-flow": "exception",
    "config-key": "config",
    "design-drift": "design",
    "repo-rule-unmet": "repo-rule",
    "undoes-recent-fix": "history",
    "readds-fixed-code": "history",
    "logic-flip": "logic",
    "new-dead-code": "dead",
    "untested-hub-change": "tests",
    "test-regression": "tests",
    **{f"in-symbol-{k.replace('_', '-')}": "in-symbol" for k in BODY_KINDS},
}
_SEVERITY = {"error": 0, "warning": 1, "info": 2}
_CONTEXT_ORDER = {"site": 0, "definition": 1, "caller": 3}  # a generator's own kinds (sibling, history, ...) are 2

#: a plug-in that adds flags: a security check's source → sink paths, the review skills' matches. Each flag is a dict in
#: the schema's flag shape; one whose id is already a flag adds its proof and context to it.
Generator = Callable[[Report], list[dict[str, Any]]]
#: the generators :func:`build` runs when its caller names none, as ``module:function``: each loaded on first use, so a
#: code-intel without that module still builds the checks' flags
DEFAULT_GENERATORS = ("code_intel.review.skills.flags:flags", "code_intel.review.text_links:flags")


def default_generators() -> list[Generator]:
    """The :data:`DEFAULT_GENERATORS` this code-intel has. Only the module itself being absent skips one: an import
    that fails inside it is an error."""
    found: list[Generator] = []
    for spec in DEFAULT_GENERATORS:
        module, _, name = spec.partition(":")
        try:
            found.append(getattr(importlib.import_module(module), name))
        except ModuleNotFoundError as e:
            if not e.name or not (module == e.name or module.startswith(e.name + ".")):
                raise
    return found


def generator_flags(report: Report) -> list[dict[str, Any]]:
    """The :func:`default_generators`' flags for *report*, each run once per report; one that fails adds none (the
    review's grounding reads them: a claim on code a flag showed, or citing a flag's id, rests on code-intel)."""
    out: list[dict[str, Any]] = []
    for gen in default_generators():
        try:
            out += _generated(report, gen)
        except Exception:  # noqa: BLE001,S112 -- a plug-in's bug must not stop the review; build() names it in its notes
            continue
    return out


def flag_spans(flags: list[dict[str, Any]]) -> dict[str, list[tuple[int, int, str]]]:
    """The blocks of code *flags* show, by path: ``(first, last, rule)`` per context item that has lines."""
    spans: dict[str, list[tuple[int, int, str]]] = {}
    for f in flags:
        for item in f.get("context", []):
            if item.get("path") and item.get("line"):
                first = int(item["line"])
                spans.setdefault(item["path"], []).append((first, int(item.get("end_line") or first), str(f.get("rule", ""))))
    return spans


def build(
    report: Report,
    *,
    tokens: int = DEFAULT_TOKENS,
    flag: str | None = None,
    page: int = 1,
    generators: Iterable[Generator] | None = None,
    every: bool = False,
    peers: bool = False,
) -> dict[str, Any]:
    """The review context of *report* (see :data:`SCHEMA`): every flag, ranked, with its proof and context, within
    *tokens*. *flag* with *page*: that flag's context alone, the given page of :data:`PAGE` items. *generators*: the
    plug-ins that add flags; None runs :func:`default_generators`, ``()`` none. One that fails is named in the notes;
    the other flags are still built. *every*: every flag with every context item, nothing fitted or paged: the file a
    process without the review answers this call from (:func:`answer_from`). *peers*: the change's peers and contracts
    block under ``peers`` (:func:`peers_text`), in the whole answer, not in one flag's page. Off by default: the
    review's own prompts already carry the block in their reach context; ``code-intel review-context --peers`` turns it
    on, so an agent that reads this answer sees it too."""
    started = time.perf_counter()
    extra: list[dict[str, Any]] = []
    failed: list[str] = []
    for gen in default_generators() if generators is None else generators:
        try:
            extra += _generated(report, gen)
        except Exception as exc:  # noqa: BLE001 -- a plug-in's bug must not hide the checks' own flags
            where = f"{getattr(gen, '__module__', '?')}.{getattr(gen, '__name__', '?')}"
            failed.append(f"CODE-INTEL COULD NOT SEE: the flag generator {where} failed ({type(exc).__name__}: {exc})"[:300])
    flags = _merged([flag_of(report, f) for f in report.findings], extra)
    flags.sort(key=_rank)
    for n, f in enumerate(flags, 1):
        f["rank"] = n
    if every:
        flags = [f | {"more": _more(f, 0)} for f in flags]
        budget = {"tokens": None, "used": sum(_cost(f) for f in flags), "cut": False, "every": True}
        fitted = {"budget": budget, "flags": flags, "omitted": {"flags": 0, "context_items": 0}}
    else:
        fitted = _answer(flags, tokens, flag, page)
    out = {
        "schema": SCHEMA,
        "base": {"ref": report.base, "sha": report.base_sha},
        "head": {"ref": report.head, "sha": report.head_sha},
        "timings": dict(report.stats.get("timings", {})),
        "budget": fitted["budget"],
        "changed": [_changed(c) for c in report.changed],
        "flags": fitted["flags"],
        "context": {"tests": [{"symbol": c.id, "tests": c.tests} for c in report.changed if c.tests]},
        "omitted": fitted["omitted"],
        "notes": [f"CODE-INTEL COULD NOT SEE: {p[:300]}" for p in report.problems] + list(map(unseen_note, report.not_in_graph)) + failed,
    }
    if peers and flag is None:
        out["peers"] = peers_text(report)
    out["timings"]["context_s"] = round(time.perf_counter() - started, 3)
    return out


def answer_from(full: dict[str, Any], *, tokens: int = DEFAULT_TOKENS, flag: str | None = None, page: int = 1) -> dict[str, Any]:
    """:func:`build`'s answer for *tokens*, *flag* and *page*, made from *full*, an earlier ``build(..., every=True)``
    (``code-intel review-context --all --format json``) instead of the review: the same flags, fitted and paged the
    same way. A *full* written without ``every`` holds only each flag's first page; it still answers, from that. Its
    peers block comes with the whole answer, not with one flag's page, as :func:`build` gives it."""
    flags = sorted((dict(f) for f in full.get("flags") or []), key=lambda f: f.get("rank", 10**6))
    per_answer = {"budget", "flags", "omitted"} | ({"peers"} if flag is not None else set())
    return {k: v for k, v in full.items() if k not in per_answer} | _answer(flags, tokens, flag, page)


def peers_text(report: Report) -> str:
    """The change's peers and contracts block (:func:`code_intel.review.peers.section`): the contracts of the
    repository's functions it calls, how other code calls them, and the other code that reads or writes the data it
    touches. "" when it found nothing, or when the review has no graphs to look in (its notes say why). The block has
    its own caps, apart from the flags' token budget."""
    if report.context is None:
        return ""
    from code_intel.review.peers import section  # the graph walks; only a review that asks for the block loads them

    return section(report.context)[0]


def _answer(flags: list[dict[str, Any]], tokens: int, flag: str | None, page: int) -> dict[str, Any]:
    """The budget, flags and omitted counts of one answer over the ranked *flags*: one flag's page, or all fitted."""
    if flag is not None:
        flags = [_page(f, page) for f in flags if f["id"] == flag]
        used, omitted = sum(_cost(f) for f in flags), {"flags": 0, "context_items": 0}
    else:
        flags, used, omitted = _fit(flags, tokens)
    cut = bool(omitted["flags"] or omitted["context_items"])
    return {"budget": {"tokens": tokens, "used": used, "cut": cut}, "flags": flags, "omitted": omitted}


def flag_of(report: Report, f: Finding, *, context: bool = True) -> dict[str, Any]:
    """One finding as a flag: what it says, its proof (the sites its check found) and its context (the code; a
    generator that brings its own passes ``context=False``)."""
    in_pr = report.context.diff.changed_paths() if report.context is not None else set()
    return {
        "id": f.id,
        "rule": f.rule,
        "kind": KINDS.get(f.rule, "description" if f.rule.startswith("description-") else f.rule),
        "section": "design" if f.rule in DESIGN_RULES else "in-pr",
        "severity": f.severity,
        "confidence": f.confidence,
        "symbol": f.symbol,
        "path": f.path,
        "line": f.line,
        "title": f.title,
        "proof": [{"path": e.path, "line": e.line, "in_pr": e.path in in_pr, "note": e.note, "snippet": e.snippet} for e in f.evidence],
        "context": _context(report, f, in_pr) if context else [],
    }


def _context(report: Report, f: Finding, in_pr: set[str]) -> list[dict[str, Any]]:
    """The code behind a flag, nearest first: each proof site with the lines around it, then the flagged symbol's
    definition, then its callers outside the change."""
    ctx = report.context
    if ctx is None:
        return []
    items: list[dict[str, Any]] = []
    seen: set[tuple[str, int]] = set()
    for e in f.evidence:
        if e.line and (e.path, e.line) not in seen:
            seen.add((e.path, e.line))
            snap = ctx.base if e.side == "LEFT" else ctx.head
            items.append(_item("site", snap, e.path, e.line - SITE_LINES, e.line + SITE_LINES, "", e.path in in_pr, e.note))
    node = ctx.hix.symbols.get(f.symbol) or ctx.bix.symbols.get(f.symbol)
    if node is not None:
        a, b = span(node)
        snap = ctx.head if f.symbol in ctx.hix.symbols else ctx.base
        items.append(
            _item("definition", snap, node.file_path, a, min(b, a + DEF_LINES - 1), f.symbol, node.file_path in in_pr, "the flagged symbol")
        )
        for e in ctx.hix.callers(f.symbol)[: CALLERS * 2]:
            path, line = ctx.hix.file_of(e.source_id), (e.metadata or {}).get("call_line")
            if line and path not in in_pr and (path, line) not in seen and len([i for i in items if i["kind"] == "caller"]) < CALLERS:
                seen.add((path, line))
                why = f"calls `{qual_of(f.symbol)}`"
                items.append(_item("caller", ctx.head, path, line - 3, line + 3, e.source_id, False, why))
    return [i for i in items if i["code"]]


def _item(kind: str, snap: Any, path: str, start: int, end: int, symbol: str, in_pr: bool, why: str) -> dict[str, Any]:
    lines = snap.lines(path)
    lo, hi = max(1, start), min(len(lines), end)
    code = "\n".join(f"{k:>5} | {lines[k - 1]}" for k in range(lo, hi + 1))
    return {"kind": kind, "path": path, "line": lo, "end_line": hi, "symbol": symbol, "in_pr": in_pr, "why": why, "code": code}


def _merged(flags: list[dict[str, Any]], extra: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The checks' flags, then each generator's: one with a flag's id adds the proof and context that flag lacks (a
    generator that wraps a finding sends the finding's own proof too, so it can stand alone). A flag's context then
    reads its sites, its definition, what the generators added, and its callers last, so a page holds the added items
    before more callers."""
    by_id = {f["id"]: f for f in flags}
    for g in extra:
        f = by_id.get(g.get("id"))
        if f is None:
            by_id[g["id"]] = g | {"proof": list(g.get("proof", [])), "context": list(g.get("context", []))}  # a copy: kept per report
            continue
        _extend(f["proof"], g.get("proof", []), lambda p: (p["path"], p["line"], p["note"]))
        _extend(f["context"], g.get("context", []), lambda c: (c["kind"], c["path"], c["line"]))
        added = [c for c in g.get("context", []) if c.get("line") and c["kind"] != "site"]
        f["context"] = [c for c in f["context"] if not (c["kind"] == "site" and _shown(c, f["proof"], added))]
        f["context"].sort(key=lambda c: _CONTEXT_ORDER.get(c["kind"], 2))  # stable: each kind keeps its order
    return list(by_id.values())


def _shown(site: dict[str, Any], proof: list[dict[str, Any]], blocks: list[dict[str, Any]]) -> bool:
    """A site shows the lines around proof sites; it adds nothing when the generators' blocks of code show every proof
    line in it (a sibling's whole function, say, holds the line its practice is cited on)."""
    cited = [p["line"] for p in proof if p["path"] == site["path"] and p["line"] and site["line"] <= p["line"] <= site["end_line"]]
    held = [b for b in blocks if b["path"] == site["path"]]
    return bool(cited) and all(any(b["line"] <= n <= b["end_line"] for b in held) for n in cited)


#: each report's generator results, by generator: a model calls review_context many times in one review (a page, a
#: flag), and a generator may read history; the report's findings do not change once it is built
_GENERATED: dict[int, dict[Generator, list[dict[str, Any]]]] = {}


def _generated(report: Report, gen: Generator) -> list[dict[str, Any]]:
    """*gen*'s flags for *report*, run once per report (a failure is not kept, so the next call tries again)."""
    key = id(report)
    if key not in _GENERATED:
        _GENERATED[key] = {}
        weakref.finalize(report, _GENERATED.pop, key, None)
    memo = _GENERATED[key]
    if gen not in memo:
        memo[gen] = gen(report)
    return memo[gen]


def _extend(items: list[dict[str, Any]], more: list[dict[str, Any]], key: Callable[[dict[str, Any]], Any]) -> None:
    seen = {key(i) for i in items}
    for i in more:
        if key(i) not in seen:
            seen.add(key(i))
            items.append(i)


def _rank(f: dict[str, Any]) -> tuple[Any, ...]:
    """Most severe first; then a flag whose proof reaches outside the change (what the diff cannot show); then the
    check's confidence."""
    outside = any(not p.get("in_pr") for p in f["proof"])
    return _SEVERITY.get(f["severity"], 3), not outside, -float(f.get("confidence") or 0), f["rule"], f["id"]


def _fit(flags: list[dict[str, Any]], tokens: int) -> tuple[list[dict[str, Any]], int, dict[str, int]]:
    """Every flag's head and proof first, in rank order; then their context items, a page per flag in rank order,
    while the budget lasts. What does not fit is counted in the flag's ``more`` and in ``omitted``."""
    used, kept = 0, []
    for f in flags:
        head = {k: v for k, v in f.items() if k != "context"} | {"context": []}
        cost = _cost(head)
        if used + cost > tokens:
            continue
        used += cost
        kept.append((head, f["context"]))
    for head, context in kept:
        for item in context[:PAGE]:
            cost = estimate_tokens(item["code"]) + 20
            if used + cost > tokens:
                break
            used += cost
            head["context"].append(item)
    out = []
    for head, context in kept:
        rest = len(context) - len(head["context"])
        head["more"] = _more(head, rest)
        out.append(head)
    dropped = [f for f in flags if f["id"] not in {h["id"] for h in out}]
    omitted = {"flags": len(dropped), "context_items": sum(f["more"]["remaining"] for f in out) + sum(len(f["context"]) for f in dropped)}
    return out, used, omitted


def _page(f: dict[str, Any], page: int) -> dict[str, Any]:
    items = f["context"][(page - 1) * PAGE : page * PAGE]
    rest = max(0, len(f["context"]) - page * PAGE)
    return f | {"context": items, "more": _more(f, rest, page)}


def _more(f: dict[str, Any], remaining: int, page: int = 1) -> dict[str, Any]:
    tools = [{"tool": "review_context", "args": {"flag": f["id"], "page": page + 1}}] if remaining else []
    if f.get("symbol"):
        tools += [{"tool": "callers", "args": {"symbol": f["symbol"]}}, {"tool": "impact", "args": {"symbol": f["symbol"]}}]
    return {"remaining": remaining, "tools": tools}


def _cost(f: dict[str, Any]) -> int:
    text = " ".join([f["title"], *(f"{p['path']}:{p['line']} {p['note']} {p['snippet']}" for p in f["proof"])])
    return estimate_tokens(text) + sum(estimate_tokens(i["code"]) + 20 for i in f.get("context", [])) + 30


def _changed(c: Any) -> dict[str, Any]:
    return {
        "id": c.id,
        "symbol": qual_of(c.id),
        "kind": c.kind,
        "path": c.path,
        "line": c.line,
        "change": c.change,
        "callers": c.callers,
        "callers_outside_pr": c.callers_outside_diff,
        "tests": c.tests,
        "public": c.public,
        "hub": c.hub,
    }


def markdown(ctx: dict[str, Any]) -> str:
    """The review context as a prompt section: each flag with its proof and code, most severe first. Every site is
    written ``(path:line)`` and every block of code ``(path:first-last)``, so a tool relay can keep the sites a reply
    showed and a finding that cites one counts as resting on code-intel (:class:`code_intel.review.issues.Facts`)."""
    flags = ctx["flags"]
    lines = [
        f"## CODE-INTEL FLAGS: {len(flags)} of {len(flags) + ctx['omitted']['flags']} raised about this change, ranked "
        f"(code-intel review_context; {ctx['omitted']['flags']} more did not fit)"
    ]
    for f in flags:
        place = f"{f['path']}:{f['line']}" if f.get("line") else f["path"]
        lines.append(f"\n### [{f['id']}] {f['severity'].upper()} {f['rule']} ({f['kind']}): {f['title']} ({place})")
        for p in f["proof"]:
            where = "in the PR" if p["in_pr"] else "OUTSIDE the PR"
            lines.append(f"- proof, {where}: ({p['path']}:{p['line']}) {p['note']}" + (f": `{p['snippet']}`" if p["snippet"] else ""))
        for i in f["context"]:  # an item that is not code (history, co-change) has no line, so it names no site
            place = f"{i['path']}:{i['line']}-{i['end_line']}" if i.get("line") else i["path"]
            fence = fence_for(i["code"])
            lines += [f"{i['kind']} ({place}), {i['why']}:", fence, i["code"], fence]
        if f["more"]["remaining"]:
            lines.append(f"({f['more']['remaining']} more context items: review_context(flag={f['id']}, page=2))")
    if ctx.get("peers"):  # the block's own heading, raised to this answer's level so a reader sees one heading
        heading, _, rest = ctx["peers"].partition("\n")
        lines += ["", "## " + heading.lstrip("#").strip(), _ROW_SITE.sub(r"\1(\2)", rest.rstrip())]
    return "\n".join(lines)


#: the place a peers row starts with (``- path:line in ...``, ``also path:line in ...``). Written ``(path:line)`` here,
#: as every other site of this answer, so a relay that keeps the sites a reply showed keeps these too. The JSON's
#: ``peers`` keeps the builder's rows as they are. Rows sit at most 4 spaces in (a contract head at 0, a field site at
#: 2, an ``also`` at 4); a sibling's quoted code sits at 8, and a line of it can begin like a place
#: (``self.data[start.x:10``), so it is never read as a row.
_ROW_SITE = re.compile(r"^( {0,4}(?:- )?(?:also )?)([^\s():`\[\]]+\.\w+:\d+)(?= )", re.MULTILINE)
