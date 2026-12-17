"""Graph context for a reviewer (an LLM, an agent, a person): per changed symbol, the facts a diff does not show.

The pack shares a character budget across symbols, prioritizing cross-file graph citations over local details.

Findings of the design rules (:data:`DESIGN_RULES`: a change departing from what its sibling functions share) are not
bug evidence: a practice the change leaves out is a design question, and the prompt presents graph findings as verified
facts about defects. So they never join a symbol's block. When the review asks for design notes, they are listed apart
as the repository's own patterns, the context for those notes; otherwise only the report carries them.
"""

from __future__ import annotations

from code_intel.models import Node
from code_intel.review.checks import Context, entry_point, qual_of
from code_intel.review.contracts import contract_lines
from code_intel.review.evidence import SymbolBlock, pack_evidence
from code_intel.review.model import ChangedSymbol, Finding, Report

_KIND_ORDER = {"removed": 0, "renamed": 0, "moved": 1, "modified": 2, "added": 3}


def _hunk(ctx: Context, path: str, start: int | None, end: int | None, limit: int = 30) -> list[str]:
    fd = ctx.diff.by_new().get(path) or ctx.diff.by_old().get(path)
    if fd is None or start is None:
        return []
    end = end or start
    out = []
    for h in fd.hunks:
        rem = [(ln, t) for ln, t in sorted(h.removed.items())]
        add = [(ln, t) for ln, t in sorted(h.added.items()) if start - 2 <= ln <= end + 2]
        if not add and not (fd.new_path is None or any(start - 2 <= ln <= end + 2 for ln, _ in rem)):
            continue
        out += [f"  -{t}" for _, t in rem] + [f"  +{t}" for _, t in add]
        if len(out) >= limit:
            return [*out[:limit], "  …"]
    return out


MAX_UNLISTED = 10
_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}
#: Graph rules whose findings are design context (the repository's own patterns), never bug evidence.
DESIGN_RULES = frozenset({"design-drift"})
MAX_PATTERNS = 5  # design-rule findings listed for the design notes: the strongest, not every sibling difference


def _finding(f: Finding) -> str:
    """Keep the evidence for a check attached to its title wherever the finding appears."""
    rows = [f"graph finding: {f.rule} ({f.severity}, {f.confidence:.2f}): {f.title}"]
    for e in f.evidence[:3]:
        location = f"{e.path}:{e.line}" if e.line else e.path
        side = " [base]" if e.side == "LEFT" else ""
        snippet = " ".join(e.snippet.split())[:120]
        rows.append(f"  {location}{side} {' '.join(e.note.split())[:120]}" + (f" | {snippet}" if snippet else ""))
    return "\n".join(rows)


def _unlisted_findings(report: Report, shown: set[str], limit: int) -> str:
    """Include checks on unlisted classes, modules and other symbols, highest severity first."""
    loose = [f for f in report.findings if f.source == "graph" and f.symbol not in shown and f.rule not in DESIGN_RULES]
    loose.sort(key=lambda f: (_SEVERITY_ORDER.get(f.severity, 3), -f.confidence))
    heading = "### graph findings on code not listed below (a changed class, a module, a caller)"
    room = limit - len(heading)
    rows = []
    for f in loose[:MAX_UNLISTED]:
        text = _finding(f)
        if len(text) + 1 <= room:
            rows.append(text)
            room -= len(text) + 1
    return "\n".join([heading, *rows]) if rows else ""


def _patterns(report: Report) -> str:
    """The design-rule findings, most confident first, as one block for the design notes; '' when there are none."""
    found = sorted((f for f in report.findings if f.rule in DESIGN_RULES), key=lambda f: -f.confidence)
    if not found:
        return ""
    lines = [f"- {f.path}:{f.line}: {f.title}" for f in found[:MAX_PATTERNS]]
    return "\n".join(["### the repository's own patterns this change departs from (context for design notes, not bugs)", *lines])


def pack_context(report: Report, ctx: Context, max_chars: int = 24_000, callers_per_symbol: int | None = None, *,
                 design: bool = False) -> str:
    """Markdown evidence within *max_chars*. An explicit caller limit applies after cross-file prioritization.
    *design*: the review also asks for design notes, so the design-rule findings are listed last, apart (the module
    docstring), and their room is kept before the evidence is packed."""
    by_symbol: dict[str, list[str]] = {}
    for f in report.findings:
        if f.symbol and f.rule not in DESIGN_RULES:
            by_symbol.setdefault(f.symbol, []).append(_finding(f))
    changed = sorted(report.changed, key=lambda c: (_KIND_ORDER.get(c.change, 9), -c.callers))
    blocks: list[SymbolBlock] = []
    for c in changed:
        removed = c.change in ("removed", "renamed", "moved")
        ix = ctx.bix if removed else ctx.hix
        node = ix.symbols.get(c.id)
        if node is None:
            continue
        side = " [base]" if removed else ""
        heading = f"### {c.change}: `{qual_of(c.id)}` ({c.kind}) at {c.path}:{c.line}{side}"
        details = _details(ctx, c, node, removed, by_symbol.get(c.id, []))
        blocks.append(SymbolBlock(node, ix, heading, details))
    prefix = _unlisted_findings(report, {b.node.id for b in blocks}, max_chars // 2 if blocks else max_chars)
    patterns = _patterns(report) if design else ""
    room = max_chars - len(prefix) - (2 if prefix else 0) - (len(patterns) + 2 if patterns else 0)
    text = pack_evidence(report, ctx, blocks, room, callers_per_symbol)
    return "\n\n".join(filter(None, (prefix, text, patterns)))


def _details(ctx: Context, c: ChangedSymbol, node: Node, removed: bool, findings: list[str]) -> list[str]:
    lines = _signature(ctx, c, node)
    lines.extend(_coverage(ctx, c, removed))
    contracts = contract_lines(ctx, c.id) if not removed else []  # what the functions it newly calls promise
    if contracts:
        lines.append("\n".join(contracts))
    metadata = node.metadata or {}
    dead = metadata.get("dead_status")
    if dead and dead != "alive":
        lines.append(f"dead-code status: {dead} ({metadata.get('dead_reason') or ''})")
    lines.extend(findings)
    hunk = _hunk(ctx, c.path, node.start_line, node.end_line) if not removed else []
    if hunk:
        lines.append("\n".join(["change:", *hunk]))
    return lines


def _signature(ctx: Context, c: ChangedSymbol, node: Node) -> list[str]:
    lines = []
    before = ctx.bix.symbols.get(c.id)
    old = (before.parameters or "") if before else ""
    new_params = node.parameters or ""
    if before and old != new_params:
        lines.append(f"signature: `{' '.join(old.split())}` → `{' '.join(new_params.split())}`")
    elif node.parameters:
        lines.append(f"signature: `{' '.join(node.parameters.split())[:200]}`")
    if c.change == "renamed":
        new = ctx.renamed.get(c.id)
        if new:
            lines.append(f"renamed to: `{qual_of(new)}`")
    return lines


def _coverage(ctx: Context, c: ChangedSymbol, removed: bool) -> list[str]:
    entry = entry_point(ctx.bix if removed else ctx.hix, c.id)
    if entry and not c.callers:
        callers = f"callers: unknown from the graph, not none: `{qual_of(c.id)}` is a {entry}, called by its framework"
    else:
        callers = (f"callers: {c.callers} in {c.caller_files} file(s), {c.callers_outside_diff} outside this diff"
                   + (" [hub]" if c.hub else "") + (" [public API]" if c.public else ""))
    if c.tests_selected:
        return [callers]
    if entry:
        return [callers, f"tests that reach it: unknown from the graph (a {entry}: tests reach it through a test client "
                         "or a wrapper the graph does not follow), not none"]
    return [callers, "tests that reach it: none found by the test selector"]
