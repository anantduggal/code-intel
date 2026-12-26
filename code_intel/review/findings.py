"""Graph checks as a section of the diff report (``code-intel review`` and ``code-intel pr``).

The diff report (:mod:`code_intel.review.report`) says *who depends* on what changed, from the graph built at the
head. It cannot say whether those dependents *still work*: whether a caller still binds to a changed signature,
whether an import still names a symbol that was renamed, whether an override still overrides. That needs both
sides of the change. :func:`attach` runs the checks of :mod:`code_intel.review.checks` on in-memory graphs of the
base and the head (cached by git tree) and adds their findings to the report, so the comment, the tables and the
JSON stay one report.

Why a section of that report and not a second command: one review per change. A second report on the same diff
would list the same symbols twice, with different numbers, and the reader would have to reconcile them.

If the checks fail (an unreadable tree, a git error), the dependency report includes ``checks.error``
and omits ``findings``.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from code_intel.review.model import SCHEMA

SEV_ICON = {"error": "🛑", "warning": "⚠️", "info": "ℹ️"}


def attach(
    report: dict[str, Any],
    repo: str | Path,
    spec: str | None,
    *,
    cache: bool = True,
    description: str | None = None,
    description_source: str = "",
    log: Callable[[str], None] = lambda _m: None,
    db: str | Path | None = None,
) -> dict[str, Any]:
    """Run the graph checks on *spec* (a range, as :func:`code_intel.review.engine.parse_range` reads it) and add
    them to *report*: ``findings`` (ranked, ``code-intel.review/1`` finding dicts), ``checks`` (schema, verdict,
    counts, tests_to_run, timings) and ``counts.check_errors`` / ``counts.check_warnings``. *db*: the graph that the report is from, which
    may be that of the head. Returns *report*."""
    from code_intel.review.engine import review
    from code_intel.review.snapshot import review_cache

    root = Path(repo).resolve()
    t0 = time.perf_counter()
    try:
        rep = review(root, spec, cache_dir=review_cache(root) if cache else None, log=log, ready=db)
    except Exception as exc:  # noqa: BLE001 -- the dependency report stands on its own
        report["checks"] = {"schema": SCHEMA, "error": f"{type(exc).__name__}: {exc}"}
        return report
    if description and description.strip():
        # the description is checked against the same two snapshots, so its findings cite the same graph facts
        from code_intel.review.describe import check_description, parse
        from code_intel.review.engine import _merge

        desc = parse(description, description_source or "description")
        rep.findings = _merge(rep.findings + check_description(rep, desc, repo=root))
        report["description"] = desc.to_dict()
    data = rep.to_dict()
    report["findings"] = data["findings"]
    report["checks"] = {
        "schema": SCHEMA,
        "base": data["base"],
        "head": data["head"],
        "verdict": data["summary"]["verdict"],
        "counts": data["summary"]["by_severity"],
        "tests_to_run": data["tests_to_run"],
        "notes": data["notes"],
        "seconds": round(time.perf_counter() - t0, 2),
    }
    counts = report.setdefault("counts", {})
    counts["check_errors"] = data["summary"]["by_severity"]["error"]
    counts["check_warnings"] = data["summary"]["by_severity"]["warning"]
    _mark_covered(report)
    return report


def _mark_covered(report: dict[str, Any]) -> None:
    """Mark the report's ``removed`` entries that a ``removed-still-referenced`` finding already covers.

    Both find a deleted definition that code still names; the finding has the exact referencing lines (mapped
    through the diff and re-checked on the head), so the comment shows the finding and skips the duplicate row."""
    names = {f["symbol"].rsplit(":", 2)[-2].rsplit(".", 1)[-1] for f in report.get("findings", [])
             if f["rule"] == "removed-still-referenced" and f.get("symbol", "").count(":") >= 2}
    for x in report.get("removed", []) or []:
        if x.get("name") in names:
            x["covered_by_checks"] = True


def failures(report: dict[str, Any], fail_on: tuple[str, ...]) -> list[str]:
    """``--fail-on error`` / ``warning``: graph-check findings at that severity or worse."""
    out = []
    findings = report.get("findings") or []
    errors = sum(1 for f in findings if f["severity"] == "error")
    warnings = sum(1 for f in findings if f["severity"] == "warning")
    if "error" in fail_on and errors:
        out.append(f"{errors} graph-check error(s)")
    if "warning" in fail_on and errors + warnings:
        out.append(f"{errors + warnings} graph-check error(s) or warning(s)")
    if (report.get("checks") or {}).get("error") and {"error", "warning"} & set(fail_on):
        out.append("graph checks did not run: " + report["checks"]["error"])
    return out


def markdown_lines(report: dict[str, Any], loc: Callable[[str, int | None], str], limit: int = 15) -> list[str]:
    """The "Graph checks" section of the comment: one row per finding at warning or above, worst first.

    Info findings (suspected dead code, notes) stay in the JSON: in a comment they are noise next to a broken call.
    """
    findings = [f for f in report.get("findings") or [] if f["severity"] in ("error", "warning")]
    err = (report.get("checks") or {}).get("error")
    if not findings and not err:
        return []
    lines = ["#### Graph checks", ""]
    if err:
        lines += [f"_The graph checks did not run: {_cell(err)}_", ""]
    if findings:
        lines += ["| | finding | where | evidence | fix |", "|---|---|---|---|---|"]
        def where(path: str, line: int | None, side: str | None) -> str:
            # links point at the head commit: a base-side line (removed code) is shown, not linked
            return f"`{path}:{line}` (before)" if side == "LEFT" else loc(path, line)

        for f in findings[:limit]:
            ev = f.get("evidence") or []
            outside = sum(1 for e in ev if not e.get("in_diff"))
            shown = ", ".join(where(e["path"], e.get("line"), e.get("side")) for e in ev[:3])
            more = f" +{len(ev) - 3}" if len(ev) > 3 else ""
            note = f" ({outside} outside the diff)" if outside else ""
            lines.append(f"| {SEV_ICON[f['severity']]} | **{_cell(f['title'])}** `{f['rule']}` | "
                         f"{where(f['path'], f.get('line'), f.get('side'))} | {shown}{more}{note} | {_cell(f.get('suggestion', ''))} |")
        if len(findings) > limit:
            lines.append(f"\n…and {len(findings) - limit} more (`code-intel review --json`)")
        lines.append("")
    return lines


_TEXT_ICON = {"error": "✖", "warning": "▲", "info": "·"}


def text(report: dict[str, Any], limit: int = 15, max_evidence: int = 5) -> str:
    """The graph-check findings for the terminal, printed before the dependency tables (they are what to fix)."""
    findings = report.get("findings") or []
    err = (report.get("checks") or {}).get("error")
    if err:
        return f"Graph checks did not run: {err}\n\n"
    c = (report.get("checks") or {}).get("counts", {})
    out = [(f"Graph checks: {c.get('error', 0)} error(s), {c.get('warning', 0)} warning(s), {c.get('info', 0)} note(s)"
            f" — {(report.get('checks') or {}).get('verdict', '')}"), ""]
    for f in findings[:limit]:
        where = f"{f['path']}:{f['line']}" if f.get("line") else f["path"]
        out.append(f"{_TEXT_ICON.get(f['severity'], '?')} {f['severity'].upper():7} {f['rule']:25} {where}"
                   f"  (confidence {f['confidence']:.2f})")
        out.append(f"    {f['title']}")
        if f.get("message"):
            out.append(f"    {f['message']}")
        ev = f.get("evidence") or []
        for e in ev[:max_evidence]:
            mark = "  [outside diff]" if not e.get("in_diff") and e.get("side") == "RIGHT" else ""
            out.append(f"      - {e['path']}:{e.get('line')}: {e.get('note', '')}{mark}")
            if e.get("snippet"):
                out.append(f"          {e['snippet']}")
        if len(ev) > max_evidence:
            out.append(f"      … {len(ev) - max_evidence} more")
        if f.get("suggestion"):
            out.append(f"    fix: {f['suggestion']}")
        if f.get("tests"):
            out.append(f"    tests: {' '.join(f['tests'][:4])}" + (" …" if len(f["tests"]) > 4 else ""))
        out.append("")
    if len(findings) > limit:
        out += [f"… {len(findings) - limit} more (--json for all)", ""]
    return "\n".join(out) + "\n"


def _cell(text: Any) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")
