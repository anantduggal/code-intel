"""Combine matching evidence in the published comment while keeping the report data intact."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from typing import Any

from code_intel.constants import NodeKind
from code_intel.mcp.formatting import visible_place_lines
from code_intel.review.findings import COMMENT_EVIDENCE_LIMIT, comment_findings, signature_note

_REMOVED = "removed-still-referenced"
_Site = tuple[str, str, str, str, str, int | None]  # rule, symbol, member, side, file, line


def _key(rule: str, symbol: str, site: dict[str, Any], member: str = "") -> _Site:
    return rule, symbol, member, site.get("side", "RIGHT"), site["path"], site.get("occurrence_line") or site.get("line")


def joined_evidence(report: dict[str, Any], limit: int) -> dict[str, Any]:
    """Only evidence within both comment limits can stand in for a report entry."""
    checks: dict[_Site, list[tuple[dict[str, Any], dict[str, Any], bool]]] = defaultdict(list)
    findings = [f | {"evidence": [dict(site) for site in f.get("evidence", ())]} for f in report.get("findings") or ()]
    out = report | {"findings": findings}
    for index, finding in enumerate(comment_findings(out)):
        if not (symbol := finding.get("symbol")):
            continue
        for number, site in enumerate(finding["evidence"]):
            key = _key(finding["rule"], symbol, site, site.get("member", ""))
            shown = index < limit and number < COMMENT_EVIDENCE_LIMIT
            checks[key].append((finding, site, shown))

    calls: dict[_Site, set[int | None]] = defaultdict(set)
    for row in report.get("outside_callers", ()):
        for site in row.get("broken_occurrences", ()):
            calls[_key(site["rule"], site["symbol"], site)].add(site["column"])
    removed_origins = {
        row["id"]: f"Was defined at `{row['file_path']}:{row['old_line']}` (before)."
        for row in report.get("removed") or ()
        if row.get("id") and row.get("old_line")
    }

    def match(key: _Site, column: int | None) -> tuple[dict[str, Any], dict[str, Any]] | None:
        found = checks.get(key, ())
        exact = [check for check in found if column is not None and check[1].get("column") == column]
        if not exact and len(found) == 1 and len(calls.get(key, ())) <= 1 and (column is None or found[0][1].get("column") is None):
            exact = list(found)
        if len(exact) == 1 and exact[0][2]:
            return exact[0][:2]
        return None

    def call_joined(row: dict[str, Any], site: dict[str, Any]) -> tuple[bool, str]:
        key = _key(site["rule"], site["symbol"], site)
        if site["rule"] not in ("broken-call", _REMOVED) or site.get("where") or (check := match(key, site["column"])) is None:
            return False, ""
        finding, evidence = check
        if finding["severity"] != "error":
            evidence["comment_in_caller"] = True
            column = site["column"] if site["column"] is not None else evidence.get("column")
            line = str(site["line"]) + (f":{column + 1}" if column is not None else "")
            reason = f"`{site['path']}:{line}` {site['reason']}"
            return False, " · ".join(
                part
                for part in (
                    reason,
                    evidence.get("note"),
                    signature_note(finding),
                    finding.get("suggestion"),
                    removed_origins.get(site["symbol"]) if site["rule"] == _REMOVED else "",
                )
                if part and part != site["reason"]
            )
        finding["comment_joined"] = True
        if evidence.get("column") is None and site["column"] is not None:
            evidence["column"] = site["column"]
        if row.get("kind") != NodeKind.FILE and row.get("name"):
            name = row["id"].rsplit(":", 2)[-2] if row.get("id", "").count(":") >= 2 else row["name"]
            owner = name, row["file_path"], row["start_line"]
            callers = evidence.setdefault("comment_callers", [])
            if owner not in callers:
                callers.append(owner)
        reasons = [evidence.get("note"), site["reason"]]
        if (finding.get("facts", {}).get("signature") and site["reason"].startswith("Go refuses this call")) or (
            site["rule"] == _REMOVED and site["reason"] == "it is gone" and evidence.get("note")
        ):
            reasons.pop()  # the graph evidence or signature already conveys this reason
        evidence["comment_reason"] = " · ".join(dict.fromkeys(reason for reason in reasons if reason and reason != "does not fit it"))
        return True, ""

    outside = report.get("outside_callers", ())
    visible_callers: list[dict[str, Any]] = []
    removed_in_callers: dict[_Site, int] = {}
    for row in outside[:limit]:
        shown_removals: set[_Site] = set()
        if (kept := _caller_row(row, call_joined, shown_removals)) is not None:
            for key in shown_removals:
                removed_in_callers.setdefault(key, len(visible_callers))
            visible_callers.append(kept)
    out["outside_callers"] = visible_callers
    out["comment_outside_hidden"] = max(0, len(outside) - limit)

    def named_elsewhere(key: _Site) -> bool:
        return bool(key[1]) and match(key, None) is not None

    visible_removals = 0

    def removed_row(row: dict[str, Any]) -> dict[str, Any]:
        nonlocal visible_removals
        callers: list[int] = []
        in_checks = False

        def shown(site: dict[str, Any]) -> bool:
            nonlocal in_checks
            if not (symbol := row.get("id")):
                return False
            key = _key(_REMOVED, symbol, site)
            if (check := match(key, None)) is None:
                if key not in removed_in_callers:
                    return False
                callers.append(removed_in_callers[key])
                return True
            in_checks = True
            finding, _evidence = check
            origin = row["file_path"], row["old_line"], "LEFT"
            if origin != (finding["path"], finding.get("line"), finding.get("side")):
                finding["comment_old_definition"] = origin[:2]
            return True

        references = _references(row["referenced_by"], shown)
        in_removed = bool(references) and visible_removals < limit
        visible_removals += bool(references)
        if callers and not (in_removed or in_checks) and row.get("old_line"):
            index = min(callers)
            caller = visible_callers[index]
            origin = f"`{row['name']}` was defined at `{row['file_path']}:{row['old_line']}` (before)."
            visible_callers[index] = caller | {"why": " · ".join(filter(None, (caller.get("why"), origin)))}
        return row | {"referenced_by": references}

    if report.get("removed"):
        out["removed"] = [removed_row(row) for row in report["removed"]]
    if report.get("fields"):
        out["fields"] = [_field_row(row, named_elsewhere) for row in report["fields"]]
    return out


def _caller_row(
    row: dict[str, Any],
    matches: Callable[[dict[str, Any], dict[str, Any]], tuple[bool, str]],
    removed_in_callers: set[_Site],
) -> dict[str, Any] | None:
    joined, remaining, added, explained = [], [], [], []
    for site in row.get("broken_occurrences", ()):
        shown, note = matches(row, site)
        (joined if shown else remaining).append(site)
        if note:
            added.append(note)
            explained.append(site)
    if not joined and not added:
        _shown_removals(row, remaining, explained, removed_in_callers)
        return row
    gone = {(site["line"], site["column"]) for site in joined} - {(site["line"], site["column"]) for site in remaining}
    old_places = row.get("called_at", ())
    old_lines = Counter(at[0] for at in old_places)
    line_only = Counter(at[0] for at in old_places if len(at) == 1 or at[1] is None)
    removed_lines = Counter(line for line, _column in gone)
    remaining_lines = {site["line"] for site in remaining}
    places = [
        place
        for place in old_places
        if tuple(place[:2]) not in gone
        and not (
            (len(place) == 1 or place[1] is None)
            and (old_lines[place[0]] == removed_lines[place[0]] == 1 or (line_only[place[0]] == 1 and (place[0], None) in gone))
            and place[0] not in remaining_lines
        )
    ]
    at_lines = {line for line, _column in gone} | {site["line"] for site in explained}
    call_places = []
    if at_lines.intersection(at[0] for at in places):
        call_places = [f"{at[0]}:{at[1] + 1}" if len(at) > 1 and at[1] is not None else str(at[0]) for at in places[:10]]
        if len(places) > 10:
            call_places.append(f"… ({len(places)} places)")
    display = {"called_at": places} | ({"comment_places": ", ".join(call_places)} if call_places else {})
    if not remaining:
        return row | display | {"tier": "uses_it", "why": ""} if places else None
    reasons = dict.fromkeys([*(f"`{site['target_name']}`: {site['reason']}" for site in remaining if site not in explained), *added])
    kept = row | display | {"why": " · ".join(reasons)}
    _shown_removals(kept, remaining, explained, removed_in_callers)
    return kept


def _shown_removals(
    row: dict[str, Any],
    remaining: list[dict[str, Any]],
    explained: list[dict[str, Any]],
    reported: set[_Site],
) -> None:
    """Only a location the caller row will print can stand in for a removal reference."""
    if row["tier"] != "will_break":
        return
    places = row.get("called_at", ())
    lines = {place[0] for place in places[:10]} if row.get("comment_places") else visible_place_lines(places)
    reported.update(
        _key(_REMOVED, site["symbol"], site)
        for site in remaining
        if site["rule"] == _REMOVED and not site.get("where") and (site["line"] in lines or site in explained)
    )


def _references(refs: Iterable[dict[str, Any]], matches: Callable[[dict[str, Any]], bool]) -> list[dict[str, Any]]:
    remaining = []
    for ref in refs:
        if ref.get("where") or not ref["lines"]:
            remaining.append(ref)
        elif lines := [
            line for line in ref["lines"] if not matches({"path": ref["file_path"], "line": line, "side": ref.get("side", "RIGHT")})
        ]:
            remaining.append(ref | {"lines": lines})
    return remaining


def _field_row(row: dict[str, Any], matches: Callable[[_Site], bool]) -> dict[str, Any]:
    if row.get("change") != "removed" or not (owner := row.get("class_id")):
        return row
    member = row["name"]
    definition = f"{owner.rpartition(':')[0]}.{member}:{NodeKind.FIELD}"
    groups = {kind: refs for kind in ("set_at", "read_at", "named_at") if (refs := row.get(kind)) is not None}
    named = Counter((ref["file_path"], line, ref.get("side", "RIGHT")) for refs in groups.values() for ref in refs for line in ref["lines"])

    def shown(site: dict[str, Any]) -> bool:
        if named[site["path"], site["line"], site["side"]] != 1:
            return False
        return matches(_key("field-contract", owner, site, member)) or matches(_key(_REMOVED, definition, site))

    return row | {kind: _references(refs, shown) for kind, refs in groups.items()}
