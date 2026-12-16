"""What a diff changes and what it may break, as JSON for the explorer's changes overlay (bridge branch ``changes``).

Why a module and not cypher from the page: the answer starts with ``git diff``, which cypher cannot run, and it has
to be the ``diff_impact`` tool's answer, not a look-alike. So it composes that tool's own pieces: changed files
(``_get_changed_files``, which refuses a ref that is not a commit-ish before git sees it), the symbols defined in
them, one ``_batch_bfs`` per changed symbol (the 25 most-called when there are more, as the tool does), merged
keeping each symbol's most severe tier. The tool prints counts and names; the page needs the lists, plus which
changed symbols reach each affected one, to draw and to explain them.
"""

from __future__ import annotations

from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.gitref import BadRef, bad_ref_message
from code_intel.mcp.tools.detect_changes import (
    _GRAPH_EXTENSIONS,
    _get_changed_files,
    _map_files_to_nodes,
)
from code_intel.mcp.tools.diff_impact import (
    _MAX_CHANGED_SYMBOLS,
    _merge_bfs_results,
    _rank_symbols_by_callers,
)
from code_intel.mcp.tools.impact import _TIER_ORDER, _batch_bfs

# The page draws at most this many of each list; counts stay complete. Same cap as the impact overlay.
CHANGES_MAX_SYMBOLS = 2000
# Changed symbols named per affected symbol ("reached from"): enough to explain it without bloating the payload.
ROOTS_PER_SYMBOL = 3


def changes_payload(adapter: KuzuAdapter, repo_path: str, ref: str | None, max_depth: int = 3) -> dict[str, Any]:
    """The blast radius of a diff (``ref`` as in ``diff_impact``; empty = the working tree against HEAD).

    ``counts`` equal the tool's merged tier counts, so a changed symbol that another changed symbol reaches is
    counted there too; it is flagged ``changed`` so the page can draw it as a change rather than a casualty.
    """
    depth = max(1, min(int(max_depth), 5))
    ref = (ref or "").strip() or None
    try:
        graph_files, other_files = _changed_graph_files(repo_path, ref)
    except BadRef as exc:
        return {"status": "bad_ref", "error": bad_ref_message(exc).strip().replace("**", "")}
    changed = _map_files_to_nodes(adapter, graph_files) if graph_files else []
    roots = _analysed_roots(adapter, changed)
    merged, root_map = _merge_bfs_results({s["id"]: _batch_bfs(adapter, s["id"], depth) for s in roots})
    affected = _affected_rows(merged, root_map, {s["id"] for s in changed})
    return {
        "status": "ok",
        "ref": ref,
        "max_depth": depth,
        "files": graph_files,
        "other_files": other_files,
        "changed": changed[:CHANGES_MAX_SYMBOLS],
        "changed_total": len(changed),
        "analysed": len(roots),
        "counts": {t: len(merged[t]) for t in _TIER_ORDER},
        "total": len(affected),
        "truncated": len(affected) > CHANGES_MAX_SYMBOLS,
        "affected": affected[:CHANGES_MAX_SYMBOLS],
    }


def _changed_graph_files(repo_path: str, ref: str | None) -> tuple[list[str], int]:
    """The diff's files the graph can hold, sorted, and how many other files it changed. Raises BadRef."""
    files = _get_changed_files(repo_path, ref)
    graph_files = sorted(f for f in files if f.endswith(tuple(_GRAPH_EXTENSIONS)))
    return graph_files, len(files) - len(graph_files)


def _analysed_roots(adapter: KuzuAdapter, changed: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The changed symbols the BFS starts from: all of them, or the tool's most-called few when there are more."""
    if len(changed) <= _MAX_CHANGED_SYMBOLS:
        return changed
    ranked = _rank_symbols_by_callers(adapter, [s["id"] for s in changed])
    keep = {sid for sid, _ in ranked[:_MAX_CHANGED_SYMBOLS]}
    return [s for s in changed if s["id"] in keep]


def _affected_rows(merged: dict[str, list[dict[str, Any]]], root_map: dict[str, set[str]], changed_ids: set[str]) -> list[dict[str, Any]]:
    """Every affected symbol, most severe tier first and in the impact tool's order within a tier, with the changed
    symbols that reach it (the first few by id, and how many)."""
    return [
        {
            **sym,
            "tier": tier,
            "changed": sym["id"] in changed_ids,
            "roots": sorted(root_map.get(sym["id"], ()))[:ROOTS_PER_SYMBOL],
            "root_count": len(root_map.get(sym["id"], ())),
        }
        for tier in _TIER_ORDER
        for sym in sorted(merged[tier], key=lambda s: (-s["path_confidence"], s["depth"], s["id"]))
    ]
