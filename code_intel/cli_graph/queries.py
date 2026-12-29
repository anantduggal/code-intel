"""Data for the human CLI: plain dicts built on the MCP tool cores (impact BFS, dead-code query, diff mapping).

Each function returns JSON-ready data; ``render.py`` turns it into terminal tables and ``--json`` prints it as is.
Nothing here formats text, so the PR comment and ``code-intel prepush`` reuse the same numbers.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from code_intel.cli_graph.resolve import caller_counts
from code_intel.constants import DEFINITION_KINDS, MAY_RUN, RUNS, USED_ON_VALUE
from code_intel.db import DEPENDENCY_LINKS, LINKS, among
from code_intel.mcp.tools.impact import (
    _TIER_ORDER,
    _batch_callees,
    _is_test_path,
    _seed_members,
    _test_files,
    add_uses,
    rank_impact_files,
    self_calls,
    who_reaches,
)
from code_intel.mcp.tools.own_uses import own_uses
from code_intel.mcp.tools.users import users_of

if TYPE_CHECKING:
    from code_intel.mcp.code import Source

TIER_KEYS = {
    "WILL BREAK": "will_break",
    "MAY NOT FIT": "may_not_fit",
    "USE IT DIRECTLY": "uses_it",
    "LIKELY AFFECTED": "likely_affected",
    "MAY NEED TESTING": "may_need_testing",
}


def node_info(adapter: Any, node_id: str) -> dict[str, Any]:
    rows = adapter.query(
        "SELECT id, name, kind, file_path, start_line, end_line, is_test, qualified_name, metadata FROM CodeNode WHERE id = :id",
        {"id": node_id},
    )
    if not rows:
        return {"id": node_id}
    r = rows[0]
    try:
        meta = json.loads(r[8]) if r[8] else {}
    except (TypeError, ValueError):
        meta = {}
    return {
        "id": r[0], "name": r[1], "kind": r[2], "file_path": r[3], "start_line": r[4], "end_line": r[5],
        "is_test": bool(r[6]), "qualified_name": r[7] or "",
        "dead_status": meta.get("dead_status", "alive"), "alive_reason": meta.get("alive_reason", ""),
        **({"object_export_line": line} if (line := meta.get("object_export_line")) else {}),
    }


def _slim(sym: dict[str, Any]) -> dict[str, Any]:
    out = {k: sym.get(k) for k in ("id", "name", "kind", "file_path", "start_line")}
    for k in ("depth", "via", "through", "called_at", "possible"):
        if k in sym:
            out[k] = sym[k]
    # A test file's File node carries is_test=False; the path convention catches it.
    out["is_test"] = bool(sym.get("is_test")) or _is_test_path(sym.get("file_path") or "")
    if "path_confidence" in sym:
        out["confidence"] = round(float(sym["path_confidence"]), 3)
    elif "confidence" in sym:
        out["confidence"] = round(float(sym["confidence"]), 3)
    return out


def sort_affected(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Production code before tests, then strongest path, nearest, and by location."""
    return sorted(rows, key=lambda r: (r.get("is_test", False), -r.get("confidence", 0.0), r.get("depth") or 0,
                                       r.get("file_path") or "", r.get("start_line") or 0))


def impact_data(adapter: Any, node_id: str, depth: int | None = None, source: Source | None = None) -> dict[str, Any]:
    """Blast radius of one symbol: dependents by tier, what it calls, the tests and files most likely involved, and the lines of code that
    may use it and that no link explains. ``depth``: the hops to follow, all of them without it. ``source``: the files of the project;
    without them no line is looked for."""
    from code_intel.mcp.tools.unexplained import unexplained  # here: its search asks this module what a symbol is

    seed = node_info(adapter, node_id)
    reached, shape = who_reaches(node_id, adapter, depth)
    tiers = {t: [row for row in reached if row["tier"] == t] for t in _TIER_ORDER}
    callees = _batch_callees(adapter, node_id)
    seed_is_test = bool(seed.get("is_test"))
    top_files = rank_impact_files(
        tiers, callees if seed_is_test else [], k=5,
        exclude_files={seed["file_path"]} if seed.get("file_path") else None,
    )
    return {
        "symbol": seed,
        "depth": depth,
        "tiers": {TIER_KEYS[t]: sort_affected([_slim(s) for s in tiers[t]]) for t in _TIER_ORDER},
        "counts": {TIER_KEYS[t]: len(tiers[t]) for t in _TIER_ORDER},
        "needs_only_its_shape": [{**_slim(s), "called_at": s["called_at"]} for s in shape],
        **unexplained(node_id, reached, depth, adapter, source, adapter)._asdict(),
        "calls_itself": self_calls(adapter, node_id),
        "callees": [_slim(c) for c in callees],
        "tests": _test_files(tiers),
        "top_files": top_files,
    }


def _whys(adapter: Any, targets: list[str]) -> dict[tuple[str, str], str]:
    """(caller, target) -> why a link of theirs is there though nothing in the code says the type (pipeline/used_values.py)."""
    rows = adapter.query(
        f"SELECT a.id, b.id, r.metadata FROM {LINKS} WHERE b.id {among('ids')} AND r.type = 'CALLS' AND instr(r.metadata, :tier) > 0",
        {"ids": targets, "tier": USED_ON_VALUE},
    )
    return {(caller, target): why for caller, target, meta in rows if (why := json.loads(meta).get("why"))}


def callers_data(adapter: Any, node_id: str) -> dict[str, Any]:
    """Its direct dependents (for a class, also those of its methods): ``callers``, what runs it (``may_call`` of their ``count`` only may),
    or sets or reads a field, and ``references``, what refers to it (passes it on, extends, imports or type-references it): of what runs it,
    too, only where that has a place of its own. ``own_uses``: where the class builds one of its own."""
    seed = node_info(adapter, node_id)
    members = _seed_members(adapter, node_id)
    own = own_uses(adapter, node_id)
    running, others = users_of(adapter, node_id, members, own)
    target_names = {node_id: seed.get("name", "")}
    if members:
        for r in adapter.query(f"SELECT id, name FROM CodeNode WHERE id {among('ids')}", {"ids": members}):
            target_names[r[0]] = r[1]
    whys = _whys(adapter, [node_id, *members])
    # The first: a sure one never stands below those that only may be one, of which there can be many.
    callers, references = (
        sorted(
            (
                {**_slim(r), "called_at": r["places"], "target": target_names.get(r["target_id"], r["target_id"])}
                | ({"values": r["values"]} if "values" in r else {})
                | _why(r, whys)
                for r in rows
            ),
            key=lambda c: (
                c["confidence"] <= MAY_RUN, c["is_test"], c["via"] != "CALLS", c["via"] == "READS", c["file_path"] or "", c["start_line"] or 0
            ),
        )
        for rows in (running, others)
    )
    calling = {r["id"] for r in running}
    may_call = {r["id"] for r in running if r["via"] in RUNS} - {r["id"] for r in running if r["confidence"] > MAY_RUN}
    return {
        "symbol": seed, "callers": callers, "count": len(calling), "may_call": len(may_call),
        "references": references, "own_uses": own, "calls_itself": self_calls(adapter, node_id),
    }


def _why(row: dict[str, Any], whys: dict[tuple[str, str], str]) -> dict[str, Any]:
    """``why`` the surest link of a user is there, where it is such a one."""
    why = whys.get((row["id"], row["target_id"])) if row["via"] == "CALLS" and row["confidence"] == MAY_RUN else None
    return {"why": why} if why else {}


def where_data(adapter: Any, name: str, limit: int = 25) -> dict[str, Any]:
    """Every definition of a name, with its caller count and dead-code status. Falls back to a substring match."""
    from code_intel.cli_graph.resolve import find_by_name, rank_candidates

    cands, how = find_by_name(adapter, name)
    callers = None
    if not cands:
        holds, params = f"b.kind {among('kinds')} AND instr(lower(b.name), :q) > 0", {"q": name.lower(), "kinds": sorted(DEFINITION_KINDS)}
        rows = adapter.query(
            "SELECT b.id, b.name, b.kind, b.file_path, b.start_line, b.end_line, b.is_test, b.qualified_name "
            f"FROM CodeNode b WHERE {holds}",
            params,
        )
        # A part of a name can match thousands: for them a list of ids takes the database a second, the condition 20 ms.
        callers = dict(
            adapter.query(
                f"SELECT b.id, count(*) FROM {DEPENDENCY_LINKS} WHERE {holds} AND r.type {among('types')} GROUP BY b.id",
                {**params, "types": list(RUNS)},
            )
        )
        # The few that an interface's method may run have more callers than those that name them.
        may_run = adapter.query(
            f"SELECT DISTINCT b.id FROM CodeNode b JOIN Link r ON r.source = b.num WHERE {holds} AND b.kind = 'Method' "
            "AND r.type = 'IMPLEMENTS'",
            params,
        )
        callers |= caller_counts(adapter, [r[0] for r in may_run])
        cands = [
            {"id": r[0], "name": r[1], "kind": r[2], "file_path": r[3], "start_line": r[4], "end_line": r[5],
             "is_test": bool(r[6]), "qualified_name": r[7] or ""}
            for r in rows
        ]
        how = "substring"
    ranked = rank_candidates(adapter, cands, callers)
    dead = _dead_status(adapter, [c["id"] for c in ranked[:limit]])
    out = []
    for c in ranked[:limit]:
        out.append({**{k: c.get(k) for k in ("id", "name", "kind", "file_path", "start_line", "end_line", "is_test")},
                    "callers": c.get("callers", 0), "dead_status": dead.get(c["id"], "alive")})
    return {"query": name, "match": how, "total": len(ranked), "definitions": out}


def _dead_status(adapter: Any, ids: list[str]) -> dict[str, str]:
    if not ids:
        return {}
    rows = adapter.query(f"SELECT id, metadata FROM CodeNode WHERE id {among('ids')}", {"ids": ids})
    out: dict[str, str] = {}
    for nid, meta in rows:
        try:
            out[nid] = (json.loads(meta) if meta else {}).get("dead_status", "alive")
        except (TypeError, ValueError):
            out[nid] = "alive"
    return out


def dead_data(adapter: Any, path: str | None = None, include_tests: bool = False, *,
              language: str | None = None, kind: str | None = None) -> dict[str, Any]:
    """Dead code under ``path``: the MCP tool's data core (one answer for the tool, the CLI and the PR comment)."""
    from code_intel.mcp.tools.dead_code import dead_code_data

    data = dead_code_data(adapter, path, language=language, kind=kind, include_tests=include_tests)
    keep = ("id", "name", "kind", "file_path", "start_line", "dead_reason", "dead_detail", "dead_evidence")
    return {"path": data["path"], "confirmed": [{k: s.get(k) for k in keep} for s in data["confirmed"]],
            "unreachable": [{k: s.get(k) for k in keep} for s in data["unreachable"]],
            "possibly": [{**{k: s.get(k) for k in keep}, "status": s["status"]} for s in data["possibly"]],
            "files_not_imported": data["files_not_imported"],
            "counts": {k: data["counts"][k] for k in ("confirmed", "unreachable", "possibly")}}


def merge_tiers(per_seed: dict[str, dict[str, list[dict[str, Any]]]]) -> dict[str, dict[str, Any]]:
    """Merge per-seed BFS tiers: each affected symbol once, with the seeds that reach it, all it ``uses`` directly, and ``why`` it is in a
    tier, by tier and seed. Its
    tier and confidence are the best of all its paths; its depth and edge are the shortest path's, which can be another one."""
    severity = {t: i for i, t in enumerate(reversed(_TIER_ORDER))}
    merged: dict[str, dict[str, Any]] = {}
    for root, tiers in per_seed.items():
        for tier in _TIER_ORDER:
            for s in tiers[tier]:
                cur = merged.get(s["id"])
                why = {tier: dict(s["because"])} if "because" in s else {}
                if cur is None:
                    merged[s["id"]] = {"sym": s, "tier": tier, "roots": {root}, "uses": dict(s.get("uses", {})), "why": why}
                    merged[s["id"]]["unread"] = s.get("unread", False)
                    continue
                cur["unread"] = cur["unread"] or s.get("unread", False)
                for of_tier, said in why.items():
                    cur["why"].setdefault(of_tier, {}).update(said)
                cur["roots"].add(root)
                add_uses(cur["uses"], s.get("uses", {}))
                near = min(cur["sym"], s, key=lambda r: r["depth"])
                cur["sym"] = {**near, "path_confidence": max(cur["sym"]["path_confidence"], s["path_confidence"])}
                if severity[tier] > severity[cur["tier"]]:
                    cur["tier"] = tier
    return merged


def hub_scores(adapter: Any, ids: list[str]) -> dict[str, int]:
    """Inbound CALLS count: a changed symbol with many callers is a hub."""
    return caller_counts(adapter, ids)
