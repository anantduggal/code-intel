"""One report for a diff: what changed, what it can break, and what to check before merging.

It is the single source for ``code-intel diff-impact``, ``code-intel prepush`` and the pull-request comment, so the
three always agree. Input: a graph built at the diff's new side, plus the diff itself. Output: a JSON-ready dict.

Sections:
- ``changed``: the Function / Method / Class whose lines the diff touches (innermost, see ``review.diff``)
- ``tiers``: everything that depends on them (impact BFS), each symbol once at its most severe tier
- ``outside_callers``: direct dependents the diff did not touch -- the code a reviewer has not seen
- ``importers``: files that import changed code (module-level dependents; not counted in the tiers)
- ``dead_code``: changed symbols the graph finds unreachable (``new`` when the diff added them)
- ``hubs``: changed symbols with many callers, and the tests that reach them (``tests_for``, any signal)
- ``tests``: test files to run: tests with a direct path to the change (``tests_for``), then test files the diff edits
- ``removed``: definitions the diff deletes that the graph no longer has, with the files that still name them
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from code_intel.advanced.resolve import NodeInfo, node_infos
from code_intel.advanced.tests_for import SelectedTest, select_tests
from code_intel.cli_graph.queries import (
    TIER_KEYS,
    _slim,
    hub_scores,
    merge_tiers,
    sort_affected,
)
from code_intel.mcp.tools.impact import _TIER_ORDER, _batch_bfs, _is_test_path
from code_intel.pr.diff import (
    FileDiff,
    line_in_diff,
    map_hunks_to_symbols,
    read_diff,
    removed_definitions,
)

#: A changed symbol with at least this many direct callers is a hub.
HUB_MIN_CALLERS = 8
#: BFS runs for at most this many changed symbols (most-called first); the rest are listed but not traversed.
MAX_SEEDS = 150
#: Symbols listed per section in rendered output (JSON keeps everything).
DISPLAY_LIMIT = 15


def _meta(adapter: Any, ids: list[str]) -> dict[str, dict[str, Any]]:
    if not ids:
        return {}
    rows = adapter.query("MATCH (n:CodeNode) WHERE n.id IN $ids RETURN n.id, n.metadata", {"ids": ids})
    out: dict[str, dict[str, Any]] = {}
    for nid, meta in rows:
        try:
            out[nid] = json.loads(meta) if meta else {}
        except (TypeError, ValueError):
            out[nid] = {}
    return out


def _test_files(hits: list[SelectedTest]) -> list[str]:
    """The distinct files of ``hits``, in tests_for's rank order (closest first)."""
    return list(dict.fromkeys(h.node.file_path for h in hits))


def tests_to_run(adapter: Any, targets: list[NodeInfo], diffs: list[FileDiff], roots: dict[str, Path]) -> list[str]:
    """Test files to run for ``targets``: those with a direct path to them, closest first, then test files the diff
    edits.

    The selection is ``tests_for``'s, the same as ``code-intel tests-for``. Only direct paths are kept (no hop
    through an object of a class, no name match): on click 8.3.2 → 8.3.3 they list 16 of the 17 test files that run
    the change, at precision 0.89. Every signal would list about half of click's suite. ``roots`` (graph path
    prefix → directory) lets it read fixtures' source, as ``code-intel tests-for`` does.
    """
    hits = select_tests(adapter, targets, roots=roots) if targets else []
    listed = _test_files([h for h in hits if h.depth is not None and not h.may])
    return listed + [f for f in _edited_tests(diffs) if f not in listed]


def tests_reaching(adapter: Any, target: NodeInfo, roots: dict[str, Path]) -> list[str]:
    """Test files that reach ``target`` by any of tests_for's signals, closest first; empty: no test reaches it."""
    return _test_files(select_tests(adapter, [target], roots=roots))


def _edited_tests(diffs: list[FileDiff]) -> list[str]:
    """Test files the diff adds or edits, sorted."""
    return sorted({d.path for d in diffs if d.path and d.status != "deleted" and _is_test_path(d.path)})


def build_report(
    adapter: Any,
    repo: str,
    spec: str | None = None,
    diffs: list[FileDiff] | None = None,
    depth: int = 3,
    max_seeds: int = MAX_SEEDS,
) -> dict[str, Any]:
    """Build the diff report. ``diffs`` overrides reading ``git diff <spec>`` (tests, a PR's patch)."""
    t0 = time.perf_counter()
    if diffs is None:
        diffs = read_diff(repo, spec)
    changed = map_hunks_to_symbols(adapter, diffs)
    changed_ids = [c["id"] for c in changed]
    callers_n = hub_scores(adapter, changed_ids)
    for c in changed:
        c["callers"] = callers_n.get(c["id"], 0)

    # Traverse from the most-called changed symbols first; a capped run says so.
    seeds = sorted(changed, key=lambda c: (-c["callers"], c["file_path"], c["start_line"] or 0))[:max_seeds]
    per_seed = {s["id"]: _batch_bfs(adapter, s["id"], depth) for s in seeds}
    merged = merge_tiers(per_seed)
    changed_set = set(changed_ids)
    name_of = {c["id"]: c["name"] for c in changed}

    tiers: dict[str, list[dict[str, Any]]] = {TIER_KEYS[t]: [] for t in _TIER_ORDER}
    outside: list[dict[str, Any]] = []
    importers: list[dict[str, Any]] = []  # files that import changed code (module-level dependents), kept apart
    for sid, entry in merged.items():
        if sid in changed_set:
            continue
        sym = entry["sym"]
        in_diff = line_in_diff(diffs, sym["file_path"], sym["start_line"])
        row = {**_slim(sym), "tier": TIER_KEYS[entry["tier"]], "reaches": sorted(name_of.get(r, r) for r in entry["roots"]),
               "in_diff": in_diff}
        if sym.get("kind") == "File":
            importers.append(row)
            continue
        tiers[TIER_KEYS[entry["tier"]]].append(row)
        if sym["depth"] == 1 and not in_diff:
            outside.append(row)
    order = {k: i for i, k in enumerate(TIER_KEYS.values())}
    for key, rows in tiers.items():
        tiers[key] = sort_affected(rows)
    outside.sort(key=lambda r: (r["is_test"], order[r["tier"]], -r["confidence"], r["file_path"] or "", r["start_line"] or 0))

    infos = node_infos(adapter, changed_ids)
    roots = {"": Path(repo)}  # the graph's paths are relative to the repository
    tests = tests_to_run(adapter, [infos[s["id"]] for s in seeds], diffs, roots)

    # Dead code and hubs among the changed symbols.
    meta = _meta(adapter, changed_ids)
    dead: list[dict[str, Any]] = []
    hubs: list[dict[str, Any]] = []
    for c in changed:
        m = meta.get(c["id"], {})
        status = m.get("dead_status", "alive")
        c["dead_status"] = status
        if status == "dead" and not c.get("is_test") and not _is_test_path(c["file_path"]):
            dead.append({**{k: c[k] for k in ("id", "name", "kind", "file_path", "start_line")},
                         "new": c["change"] == "added", "reason": m.get("dead_reason", "")})
        if c["callers"] >= HUB_MIN_CALLERS and not c.get("is_test"):
            reached = tests_reaching(adapter, infos[c["id"]], roots)
            hubs.append({**{k: c[k] for k in ("id", "name", "kind", "file_path", "start_line")},
                         "callers": c["callers"], "tests": reached[:5], "untested": not reached})
    hubs.sort(key=lambda h: (-h["callers"], h["file_path"]))

    files = [
        {"path": d.path or d.old_path, "status": d.status, "added": d.added_lines, "removed": d.removed_lines}
        for d in diffs
    ]
    removed = removed_definitions(adapter, diffs)
    counts = {k: len(v) for k, v in tiers.items()}
    return {
        "spec": spec or "HEAD (working tree)",
        "files": files,
        "changed": [
            {k: c.get(k) for k in ("id", "name", "kind", "file_path", "start_line", "end_line", "change",
                                   "lines_changed", "callers", "dead_status", "is_test")}
            for c in changed
        ],
        "tiers": tiers,
        "counts": {**counts, "affected": sum(counts.values()), "changed": len(changed),
                   "outside_callers": len(outside), "files": len(files), "removed": len(removed),
                   "importing_files": len(importers),
                   "removed_referenced": sum(1 for r in removed if r["referenced_by"]),
                   "new_dead": sum(1 for d in dead if d["new"]), "untested_hubs": sum(1 for h in hubs if h["untested"])},
        "outside_callers": outside,
        "importers": sorted(importers, key=lambda r: r["file_path"] or ""),
        "dead_code": dead,
        "hubs": hubs,
        "tests": tests,
        "removed": removed,
        "traversed": len(seeds),
        "capped": len(changed) > len(seeds),
        "depth": depth,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }
