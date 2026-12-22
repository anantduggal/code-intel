"""One report for a diff: what changed, what it can break, and what to check before merging.

It is the single source for ``code-intel diff-impact``, ``code-intel prepush`` and the pull-request comment, so the
three always agree. Input: a graph built at the diff's new side, plus the diff itself. Output: a JSON-ready dict.

Sections:
- ``changed``: the Function / Method / Class whose lines the diff touches (see ``review.touched``); ``text`` when only
  its docstring, comments or layout changed: listed, and its tests are, but nothing depends on it
- ``tiers``: everything that depends on them (impact BFS), each symbol once at its most severe tier
- ``outside_callers``: direct dependents the diff did not touch -- the code a reviewer has not seen
- ``importers``: files that import changed code (module-level dependents; not counted in the tiers)
- ``dead_code``: changed symbols the graph finds unreachable (``new`` when the diff added them)
- ``hubs``: changed symbols with many callers, and the tests that reach them (``tests_for``, any signal)
- ``tests``: test files to run: tests with a direct path to the change (``tests_for``), then test files the diff edits
- ``removed``: definitions the diff deletes that the graph no longer has or that code still uses: where that code breaks
  (``referenced_by``; the symbols around it are in the tiers too, ``via`` REMOVED), and where the class of the object is
  not known, so nothing can be said (``unclear``)
"""

from __future__ import annotations

import json
import pickle
import time
from pathlib import Path
from typing import Any

from code_intel.advanced.graphview import MemoryView
from code_intel.advanced.resolve import NodeInfo, node_infos
from code_intel.advanced.tests_for import SelectedTest, Selector
from code_intel.cli_graph.queries import (
    TIER_KEYS,
    _slim,
    hub_scores,
    merge_tiers,
    sort_affected,
)
from code_intel.graph_diff import load_graph
from code_intel.mcp.tools.impact import _TIER_ORDER, _batch_bfs, _classify_tier, _is_test_path
from code_intel.pr.diff import (
    FileDiff,
    line_in_diff,
    read_diff,
    touched_in_graph,
)
from code_intel.pr.removed import RemovedImpact, removed_impact
from code_intel.review.removed_uses import unnoticed
from code_intel.review.touched import Touched, range_diff, touched_symbols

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


def tests_to_run(selector: Selector, targets: list[NodeInfo], diffs: list[FileDiff]) -> list[str]:
    """Test files to run for ``targets``: those with a direct path to them, closest first, then test files the diff
    edits.

    The selection is ``tests_for``'s, the same as ``code-intel tests-for``. Only direct paths are kept (no hop
    through an object of a class, no name match): on click 8.3.2 → 8.3.3 they list 16 of the 17 test files that run
    the change, at precision 0.89. Every signal would list about half of click's suite. The selector reads
    fixtures' source from the repository, as ``code-intel tests-for`` does.
    """
    hits = selector.select(targets) if targets else []
    listed = _test_files([h for h in hits if h.depth is not None and not h.may])
    return listed + [f for f in _edited_tests(diffs) if f not in listed]


def tests_reaching(selector: Selector, target: NodeInfo) -> list[str]:
    """Test files that reach ``target`` by any of tests_for's signals, closest first; empty: no test reaches it."""
    return _test_files(selector.select([target]))


def _edited_tests(diffs: list[FileDiff]) -> list[str]:
    """Test files the diff adds or edits, sorted."""
    return sorted({d.path for d in diffs if d.path and d.status != "deleted" and _is_test_path(d.path)})


#: What reading a graph pickle raises when it is from another code-intel version or damaged.
_UNREADABLE = (OSError, EOFError, pickle.UnpicklingError, AttributeError, ImportError, IndexError, TypeError, ValueError)


def _selection_graph(adapter: Any) -> Any:
    """What the report's test selection walks: an in-memory view of the build's ``graph.pickle`` beside the database
    the adapter opened, else the database itself.

    The selection takes a few hundred graph reads per changed symbol. From memory each is a dict lookup, not a Cypher
    query, so the report is 2-7x faster (median 3.3x over 9 changes), with the same tests: the two views answer every
    read alike (test_advanced_tests_for). The build writes the pickle and the database into the same revision, and
    the adapter's path is that revision's, resolved once. A pickle that cannot be read (another version's, a damaged
    one) leaves the database to answer."""
    path = getattr(adapter, "path", None)
    pickled = Path(path).parent / "graph.pickle" if path else None
    if pickled is None or not pickled.is_file():
        return adapter
    try:
        graph = load_graph(pickled)
    except _UNREADABLE:
        return adapter
    return MemoryView(graph)


def build_report(
    adapter: Any,
    repo: str,
    spec: str | None = None,
    depth: int = 3,
    max_seeds: int = MAX_SEEDS,
) -> dict[str, Any]:
    """Build the report for the diff ``spec`` names in ``repo``."""
    t0 = time.perf_counter()
    diffs = read_diff(repo, spec)
    two_sided = range_diff(Path(repo), spec)
    touched = touched_symbols(Path(repo), two_sided)
    changed = _changed(adapter, touched)
    unseen = unnoticed(adapter, Path(repo), two_sided, {t.node.id: t.dropped for t in touched.symbols})
    code = [c for c in changed if c["change"] != "text" and c["id"] not in unseen]  # a docstring breaks no caller
    seeds = _seeds(code, max_seeds)
    removed = removed_impact(adapter, repo, two_sided, touched.removed)
    tiers, outside, importers = _affected(adapter, code, seeds, removed, diffs, depth)
    infos = node_infos(adapter, [c["id"] for c in changed])
    # One selection for the tests to run and every hub: each source file and test fact is read once, not per hub.
    selector = Selector(_selection_graph(adapter), roots={"": Path(repo)})  # graph paths are relative to the repo
    # Tests, though, may read a docstring: click prints it as help.
    tests = tests_to_run(selector, [infos[s["id"]] for s in _seeds(changed, max_seeds)], diffs)
    dead, hubs = _dead_and_hubs(adapter, changed, infos, selector)
    files = _files(diffs)
    return {
        "spec": spec or "HEAD (working tree)",
        "files": files,
        "changed": [{k: c.get(k) for k in _CHANGED_KEYS} for c in changed],
        "tiers": tiers,
        "counts": _counts(tiers, changed, outside, files, removed.listed, importers, dead, hubs),
        "outside_callers": outside,
        "importers": sorted(importers, key=lambda r: r["file_path"] or ""),
        "dead_code": dead,
        "hubs": hubs,
        "tests": tests,
        "removed": removed.listed,
        "traversed": len(seeds),
        "capped": len(code) > len(seeds),
        "depth": depth,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000),
    }


_CHANGED_KEYS = ("id", "name", "kind", "file_path", "start_line", "end_line", "change", "lines_changed", "callers", "dead_status", "is_test")
_SYMBOL_KEYS = ("id", "name", "kind", "file_path", "start_line")


def _seeds(changed: list[dict[str, Any]], max_seeds: int) -> list[dict[str, Any]]:
    """The changed symbols to traverse from: the most-called first, at most max_seeds (a capped run says so)."""
    return sorted(changed, key=lambda c: (-c["callers"], c["file_path"], c["start_line"] or 0))[:max_seeds]


def _files(diffs: list[FileDiff]) -> list[dict[str, Any]]:
    return [{"path": d.path or d.old_path, "status": d.status, "added": d.added_lines, "removed": d.removed_lines} for d in diffs]


def _changed(adapter: Any, touched: Touched) -> list[dict[str, Any]]:
    """The symbols the diff touches, each with how many callers it has."""
    changed = touched_in_graph(adapter, touched.symbols)
    callers_n = hub_scores(adapter, [c["id"] for c in changed])
    for c in changed:
        c["callers"] = callers_n.get(c["id"], 0)
    return changed


def _affected(
    adapter: Any, changed: list[dict[str, Any]], seeds: list[dict[str, Any]], removed: RemovedImpact, diffs: list[FileDiff], depth: int
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], list[dict[str, Any]]]:
    """What depends on the seeds or still uses what was removed, by tier; the direct callers outside the diff; the files
    that import changed code (module-level dependents, kept apart). A changed symbol is a dependent only when it breaks."""
    merged = merge_tiers({s["id"]: _batch_bfs(adapter, s["id"], depth) for s in seeds})
    for sid in _constructing(adapter, [s["id"] for s in seeds if s["name"] == "__init__"]) & merged.keys():
        merged[sid]["sym"] = {**merged[sid]["sym"], "depth": 1, "via": "CALLS"}
    name_of = {c["id"]: c["name"] for c in changed}
    tiers: dict[str, list[dict[str, Any]]] = {TIER_KEYS[t]: [] for t in _TIER_ORDER}
    outside: list[dict[str, Any]] = []
    importers: list[dict[str, Any]] = []
    _add_users(merged, removed.users)
    for sid, entry in merged.items():
        if sid in name_of and entry["sym"]["via"] != "REMOVED":
            continue
        row = _row(entry, name_of, diffs)
        if entry["sym"].get("kind") == "File":
            importers.append(row)
            continue
        tiers[row["tier"]].append(row)
        if entry["sym"]["depth"] == 1 and not row["in_diff"] and sid not in name_of:
            outside.append(row)
    outside.sort(key=_outside_order)
    return {key: sort_affected(rows) for key, rows in tiers.items()}, outside, importers


def _add_users(merged: dict[str, dict[str, Any]], users: dict[str, dict[str, Any]]) -> None:
    """Put the code that uses removed definitions among the dependents; one already there keeps what it reaches."""
    for sid, row in users.items():
        tier = _classify_tier(row["path_confidence"])
        have = merged.setdefault(sid, {"sym": row, "tier": tier, "roots": set()})
        have["roots"] |= row["uses"]
        if row["path_confidence"] >= have["sym"]["path_confidence"]:
            have["sym"], have["tier"] = row, tier


def _constructing(adapter: Any, inits: list[str]) -> set[str]:
    """The code that builds an object with one of these ``__init__``: the graph has it call the class, and the class
    call the ``__init__``, but it is the ``__init__``'s direct caller."""
    if not inits:
        return set()
    rows = adapter.query(
        "MATCH (s:CodeNode)-[r:CodeRelation]->(c:CodeNode)-[q:CodeRelation]->(i:CodeNode) "
        "WHERE i.id IN $inits AND c.kind = 'Class' AND r.type = 'CALLS' AND q.type = 'CALLS' RETURN DISTINCT s.id",
        {"inits": inits},
    )
    return {r[0] for r in rows}


def _row(entry: dict[str, Any], name_of: dict[str, Any], diffs: list[FileDiff]) -> dict[str, Any]:
    """One dependent: the symbol, its tier, the changed symbols it reaches, and whether the diff touches it."""
    sym = entry["sym"]
    return {
        **_slim(sym),
        "tier": TIER_KEYS[entry["tier"]],
        "reaches": sorted(name_of.get(r, r) for r in entry["roots"]),
        "in_diff": line_in_diff(diffs, sym["file_path"], sym["start_line"]),
    }


_TIER_RANK = {k: i for i, k in enumerate(TIER_KEYS.values())}


def _outside_order(r: dict[str, Any]) -> tuple[Any, ...]:
    """Callers outside the diff: code before tests, the worst tier first, then the most confident, then by place."""
    return (r["is_test"], _TIER_RANK[r["tier"]], -r["confidence"], r["file_path"] or "", r["start_line"] or 0)


def _dead_and_hubs(
    adapter: Any, changed: list[dict[str, Any]], infos: dict[str, NodeInfo], selector: Selector
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The changed symbols the graph calls dead, and the hubs (many callers) with the tests that reach them. Sets
    each changed symbol's dead_status."""
    meta = _meta(adapter, [c["id"] for c in changed])
    dead: list[dict[str, Any]] = []
    hubs: list[dict[str, Any]] = []
    for c in changed:
        m = meta.get(c["id"], {})
        c["dead_status"] = m.get("dead_status", "alive")
        if c["dead_status"] == "dead" and not c.get("is_test") and not _is_test_path(c["file_path"]):
            dead.append({**{k: c[k] for k in _SYMBOL_KEYS}, "new": c["change"] == "added", "reason": m.get("dead_reason", "")})
        if c["callers"] >= HUB_MIN_CALLERS and c["change"] != "text" and not c.get("is_test"):
            reached = tests_reaching(selector, infos[c["id"]])
            hubs.append({**{k: c[k] for k in _SYMBOL_KEYS}, "callers": c["callers"], "tests": reached[:5], "untested": not reached})
    hubs.sort(key=lambda h: (-h["callers"], h["file_path"]))
    return dead, hubs


def _counts(
    tiers: dict[str, list[dict[str, Any]]],
    changed: list[dict[str, Any]],
    outside: list[dict[str, Any]],
    files: list[dict[str, Any]],
    removed: list[dict[str, Any]],
    importers: list[dict[str, Any]],
    dead: list[dict[str, Any]],
    hubs: list[dict[str, Any]],
) -> dict[str, int]:
    counts = {k: len(v) for k, v in tiers.items()}
    return {
        **counts,
        "affected": sum(counts.values()),
        "changed": len(changed),
        "outside_callers": len(outside),
        "files": len(files),
        "removed": len(removed),
        "importing_files": len(importers),
        "removed_referenced": sum(1 for r in removed if r["referenced_by"]),
        "unclear_uses": sum(len(ref["lines"]) for r in removed for ref in r["unclear"]),
        "new_dead": sum(1 for d in dead if d["new"]),
        "untested_hubs": sum(1 for h in hubs if h["untested"]),
    }
