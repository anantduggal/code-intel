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
COMMENT_EVIDENCE_LIMIT = 3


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
    return report


def comment_findings(report: dict[str, Any]) -> list[dict[str, Any]]:
    return [f for f in report.get("findings") or [] if f["severity"] in ("error", "warning")]


def signature_note(finding: dict[str, Any]) -> str:
    facts = finding.get("facts", {})
    before, after = facts.get("previous_signature"), facts.get("signature")
    if before and after and before != after:
        return f"Was `{before}`, now `{after}`."
    return f"Now `{after}`." if after else ""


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
    findings = comment_findings(report)
    err = (report.get("checks") or {}).get("error")
    selected = []
    for f in findings[:limit]:
        ev = f.get("evidence") or []
        visible = [e for e in ev[:COMMENT_EVIDENCE_LIMIT] if not e.get("comment_in_caller")]
        if not ev or visible or len(ev) > COMMENT_EVIDENCE_LIMIT:
            selected.append((f, ev, visible))
    if not selected and not err and len(findings) <= limit:
        return []
    lines = ["#### Graph checks", ""]
    if err:
        lines += [f"_The graph checks did not run: {_cell(err)}_", ""]
    if selected:
        lines += ["| | finding | where | evidence | fix |", "|---|---|---|---|---|"]

        def where(path: str, line: int | None, side: str | None) -> str:
            # links point at the head commit: a base-side line (removed code) is shown, not linked
            return f"`{path}:{line}` (before)" if side == "LEFT" else loc(path, line)

        for f, ev, visible in selected:
            outside = sum(1 for e in ev if not e.get("in_diff"))
            by_reason: dict[str, list[str]] = {}
            for e in visible:
                place = (
                    where(e["path"], e.get("occurrence_line") or e.get("line"), e.get("side"))
                    + (f" (column {e['column'] + 1})" if e.get("column") is not None else "")
                    + "".join(
                        f" in `{_cell(name)}`" + (f" defined at {loc(path, line)}" if (path, line) != (e["path"], e.get("line")) else "")
                        for name, path, line in e.get("comment_callers", ())
                    )
                )
                by_reason.setdefault(e.get("comment_reason") or "", []).append(place)
            shown = ", ".join(", ".join(places) + (f" — {_cell(reason)}" if reason else "") for reason, places in by_reason.items())
            more = f" +{len(ev) - COMMENT_EVIDENCE_LIMIT}" if len(ev) > COMMENT_EVIDENCE_LIMIT else ""
            note = f" ({outside} outside the diff)" if outside else ""
            signature = signature_note(f) if f.get("comment_joined") else ""
            signature = " " + _cell(signature) if signature else ""
            old = f.get("comment_old_definition")
            origin = f" · was defined at {where(old[0], old[1], 'LEFT')}" if old else ""
            lines.append(
                f"| {SEV_ICON[f['severity']]} | **{_cell(f['title'])}** `{f['rule']}` | "
                f"{where(f['path'], f.get('line'), f.get('side'))}{origin} | {shown}{more}{note}{signature} | {_cell(f.get('suggestion', ''))} |"
            )
        lines.append("")
    if len(findings) > limit:
        lines += [f"…and {len(findings) - limit} more (`code-intel review --json`)", ""]
    return lines


_TEXT_ICON = {"error": "✖", "warning": "▲", "info": "·"}


def text(report: dict[str, Any], limit: int = 15, max_evidence: int = 5) -> str:
    """The graph-check findings for the terminal, printed before the dependency tables (they are what to fix)."""
    findings = report.get("findings") or []
    err = (report.get("checks") or {}).get("error")
    if err:
        return f"Graph checks did not run: {err}\n\n"
    c = (report.get("checks") or {}).get("counts", {})
    out = [
        (
            f"Graph checks: {c.get('error', 0)} error(s), {c.get('warning', 0)} warning(s), {c.get('info', 0)} note(s)"
            f" — {(report.get('checks') or {}).get('verdict', '')}"
        ),
        "",
    ]
    for f in findings[:limit]:
        where = f"{f['path']}:{f['line']}" if f.get("line") else f["path"]
        out.append(
            f"{_TEXT_ICON.get(f['severity'], '?')} {f['severity'].upper():7} {f['rule']:25} {where}  (confidence {f['confidence']:.2f})"
        )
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
