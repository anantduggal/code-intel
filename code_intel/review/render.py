"""Render a review report: terminal text, or markdown for a PR comment."""

from __future__ import annotations

from code_intel.review.model import Finding, Report

_ICON = {"error": "✖", "warning": "▲", "info": "·"}


def _loc(path: str, line: int | None) -> str:
    return f"{path}:{line}" if line else path


def _short(sha: str) -> str:
    return sha if sha == "WORKTREE" else sha[:10]


def render_text(report: Report, max_evidence: int = 5) -> str:
    c = report.counts()
    out = [
        f"code-intel review {report.base} ({_short(report.base_sha)}) → {report.head} ({_short(report.head_sha)})",
        (f"{len(report.files)} file(s), {len(report.changed)} changed symbol(s): "
         f"{c['error']} error(s), {c['warning']} warning(s), {c['info']} note(s) — {report.verdict()}"),
        *_prefixed("INCOMPLETE REVIEW: ", report.problems),
        "",
    ]
    for f in report.ranked():
        out.append(f"{_ICON.get(f.severity, '?')} {f.severity.upper():7} {f.rule:25} {_loc(f.path, f.line)}"
                   f"  (confidence {f.confidence:.2f})")
        out.append(f"    {f.title}")
        if f.message:
            out.append(f"    {f.message}")
        for e in f.evidence[:max_evidence]:
            mark = "" if e.in_diff else "  [outside diff]" if e.side == "RIGHT" else ""
            out.append(f"      - {_loc(e.path, e.line)}: {e.note}{mark}")
            if e.snippet:
                out.append(f"          {e.snippet}")
        if len(f.evidence) > max_evidence:
            out.append(f"      … {len(f.evidence) - max_evidence} more")
        if f.suggestion:
            out.append(f"    fix: {f.suggestion}")
        if f.tests:
            out.append(f"    tests: {' '.join(f.tests[:4])}" + (" …" if len(f.tests) > 4 else ""))
        out.append("")
    hot = sorted((s for s in report.changed if s.callers), key=lambda s: -s.callers)[:8]
    if hot:
        out.append("Blast radius (changed symbols by callers):")
        for s in hot:
            out.append(f"  {s.change:9} {s.name:32} {s.callers:4} callers in {s.caller_files} file(s), "
                       f"{s.callers_outside_diff} outside the diff, {s.tests_selected} test(s){'  [hub]' if s.hub else ''}"
                       f"{'  [public]' if s.public else ''}")
        out.append("")
    if report.tests_to_run:
        out.append(f"Tests that reach the change ({len(report.tests_to_run)}): " + " ".join(report.tests_to_run[:10])
                   + (" …" if len(report.tests_to_run) > 10 else ""))
    for n in report.notes:
        out.append(f"note: {n}")
    el = report.stats.get("elapsed_s")
    if el is not None:
        out.append(f"({el:.1f}s)")
    return "\n".join(out).rstrip() + "\n"


def _md_finding(f: Finding, max_evidence: int) -> list[str]:
    lines = [f"#### {_ICON.get(f.severity, '')} {f.title}",
             f"`{f.rule}` · **{f.severity}** · confidence {f.confidence:.2f} · `{_loc(f.path, f.line)}`", ""]
    if f.message:
        lines += [f.message, ""]
    for e in f.evidence[:max_evidence]:
        where = "" if e.in_diff else " _(outside this diff)_" if e.side == "RIGHT" else ""
        lines.append(f"- `{_loc(e.path, e.line)}`{where}: {e.note}" + (f" — `{e.snippet}`" if e.snippet else ""))
    if len(f.evidence) > max_evidence:
        lines.append(f"- … {len(f.evidence) - max_evidence} more")
    if f.evidence:
        lines.append("")
    if f.suggestion:
        lines += [f"**Fix:** {f.suggestion}", ""]
    if f.tests:
        lines += ["**Tests that reach it:** " + ", ".join(f"`{t}`" for t in f.tests[:5]), ""]
    return lines


def _prefixed(prefix: str, lines: list[str], end: str = "") -> list[str]:
    return [f"{prefix}{line}{end}" for line in lines]


def render_markdown(report: Report, max_evidence: int = 8) -> str:
    c = report.counts()
    lines = [
        "### code-intel review",
        "",
        (f"`{report.base}` → `{report.head}` · {len(report.files)} file(s) · {len(report.changed)} changed symbol(s) · "
         f"**{c['error']}** error(s), **{c['warning']}** warning(s), {c['info']} note(s)"),
        "",
        *_prefixed("> **Incomplete review:** ", report.problems, end="\n"),
    ]
    if not report.findings:
        lines += ["No findings from the graph checks.", ""]
    for f in report.ranked():
        lines += _md_finding(f, max_evidence)
    hot = sorted((s for s in report.changed if s.callers), key=lambda s: -s.callers)[:10]
    if hot:
        lines += ["<details><summary>Blast radius</summary>", "", "| symbol | change | callers | files | outside diff | tests |",
                  "|---|---|---:|---:|---:|---:|"]
        for s in hot:
            lines.append(f"| `{s.name}` | {s.change} | {s.callers} | {s.caller_files} | {s.callers_outside_diff} | {s.tests_selected} |")
        lines += ["", "</details>", ""]
    if report.tests_to_run:
        lines += ["<details><summary>Tests that reach the change</summary>", "",
                  *[f"- `{t}`" for t in report.tests_to_run[:30]], "", "</details>", ""]
    return "\n".join(lines)
