"""Graph context for a reviewer (an LLM, an agent, a person): per changed symbol, the facts a diff does not show.

For each changed symbol, most-called first: its signature before and after, its callers with the calling line (the
ones outside the diff marked), the tests that reach it, and the graph findings about it. The text is bounded
(``max_chars``) so it fits a prompt next to the diff.
"""

from __future__ import annotations

from code_intel.review.checks import Context, entry_point, qual_of
from code_intel.review.model import Report

_KIND_ORDER = {"removed": 0, "renamed": 0, "moved": 1, "modified": 2, "added": 3}


def _callers(ctx: Context, sid: str, side: str, limit: int) -> list[str]:
    ix, snap = (ctx.hix, ctx.head) if side == "head" else (ctx.bix, ctx.base)
    out = []
    seen = set()
    for e in ix.callers(sid):
        path = ix.file_of(e.source_id)
        line = (e.metadata or {}).get("call_line")
        if (path, line) in seen:
            continue
        seen.add((path, line))
        mark = "" if ctx.changed_file(path) else " [outside diff]"
        out.append(f"  - {path}:{line} in {qual_of(e.source_id)}{mark}: {snap.line(path, line).strip()[:120]}")
        if len(out) >= limit:
            break
    return out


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


MAX_UNLISTED = 10  # graph findings shown whose symbol is not a listed changed symbol
_SEVERITY_ORDER = {"error": 0, "warning": 1, "info": 2}


def _unlisted_findings(report: Report, shown: set[str]) -> list[str]:
    """The graph findings no changed-symbol block carries (their symbol is a modified class, a module, or none): a
    check about a class's fields or a module's config would otherwise never reach the model. Most severe and most
    confident first."""
    loose = [f for f in report.findings if f.source == "graph" and f.symbol not in shown]
    loose.sort(key=lambda f: (_SEVERITY_ORDER.get(f.severity, 3), -f.confidence))
    return [f"graph finding: {f.rule} ({f.severity}, {f.confidence:.2f}): {f.title}" for f in loose[:MAX_UNLISTED]]


def pack_context(report: Report, ctx: Context, max_chars: int = 24_000, callers_per_symbol: int = 8) -> str:
    """Markdown context for every changed symbol, ranked by callers, cut at *max_chars*."""
    by_symbol: dict[str, list[str]] = {}
    for f in report.findings:
        if f.symbol:
            by_symbol.setdefault(f.symbol, []).append(f"{f.rule} ({f.severity}, {f.confidence:.2f}): {f.title}")
    changed = sorted(report.changed, key=lambda c: (_KIND_ORDER.get(c.change, 9), -c.callers))
    blocks: list[str] = []
    for c in changed:
        removed = c.change in ("removed", "renamed", "moved")
        ix = ctx.bix if removed else ctx.hix
        node = ix.symbols.get(c.id)
        if node is None:
            continue
        lines = [f"### {c.change}: `{qual_of(c.id)}` ({c.kind}) at {c.path}:{c.line}"]
        before = ctx.bix.symbols.get(c.id)
        after = ctx.hix.symbols.get(c.id)
        if before is not None and after is not None and (before.parameters or "") != (after.parameters or ""):
            lines.append(f"signature: `{' '.join((before.parameters or '').split())}` → "
                         f"`{' '.join((after.parameters or '').split())}`")
        elif node.parameters:
            lines.append(f"signature: `{' '.join(node.parameters.split())[:200]}`")
        if c.change == "renamed":
            new = ctx.renamed.get(c.id)
            lines.append(f"renamed to: `{qual_of(new)}`" if new else "")
        entry = entry_point(ctx.bix if removed else ctx.hix, c.id)
        if entry and not c.callers:
            lines.append(f"callers: unknown from the graph, not none: `{qual_of(c.id)}` is a {entry}, called by its framework")
        else:
            lines.append(f"callers: {c.callers} in {c.caller_files} file(s), {c.callers_outside_diff} outside this diff"
                         + (" (before the change)" if removed else "") + (" [hub]" if c.hub else "")
                         + (" [public API]" if c.public else ""))
        lines += _callers(ctx, c.id, "base" if removed else "head", callers_per_symbol)
        if c.tests:
            lines.append("tests that reach it: " + ", ".join(c.tests[:6]))
        elif entry:
            lines.append(f"tests that reach it: unknown from the graph (a {entry}: tests reach it through a test client "
                         "or a wrapper the graph does not follow), not none")
        else:
            lines.append("tests that reach it: none found (4 hops)")
        dead = (node.metadata or {}).get("dead_status")
        if dead and dead != "alive":
            lines.append(f"dead-code status: {dead} ({(node.metadata or {}).get('dead_reason') or ''})")
        for g in by_symbol.get(c.id, []):
            lines.append(f"graph finding: {g}")
        hunk = _hunk(ctx, c.path, node.start_line, node.end_line) if not removed else []
        if hunk:
            lines.append("change:")
            lines += hunk
        blocks.append("\n".join(x for x in lines if x))
    shown = {c.id for c in changed}
    loose = _unlisted_findings(report, shown)
    if loose:
        blocks.insert(0, "\n".join(["### graph findings on code not listed below (a changed class, a module, a caller)", *loose]))
    out: list[str] = []
    used = 0
    for b in blocks:
        if used + len(b) > max_chars:
            out.append(f"… {len(blocks) - len(out)} more changed symbol(s) not shown")
            break
        out.append(b)
        used += len(b) + 2
    return "\n\n".join(out)
