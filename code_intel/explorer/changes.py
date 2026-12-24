"""What a diff changes and what it may break, as JSON for the explorer's changes overlay (bridge branch ``changes``).

Why a module and not one of the page's questions to the graph: the answer starts with ``git diff``, and it has
to be the ``diff_impact`` tool's answer, not a look-alike. So it composes that tool's own pieces: changed files
(``_get_changed_files``, which refuses a ref that is not a commit-ish before git sees it), the symbols the diff touches
(``read_change``) and what depends on them (``dependents``, from the 25 most-called when there are more). The tool prints counts and names; the page needs the lists, plus which
changed symbols reach each affected one, to draw and to explain them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from code_intel.db import GraphStore
from code_intel.gitref import BadRef, bad_ref_message
from code_intel.mcp.formatting import format_changed_field
from code_intel.mcp.tools.detect_changes import (
    _get_changed_files,
    _is_graph_file,
)
from code_intel.mcp.tools.diff_impact import tiers_of
from code_intel.mcp.tools.impact import _TIER_ORDER
from code_intel.pr.change_impact import dependents, read_change
from pipeline.languages import load_plugins
from pipeline.languages.of_file import language_of

# The page draws at most this many of each list; counts stay complete. Same cap as the impact overlay.
CHANGES_MAX_SYMBOLS = 2000
# Changed symbols named per affected symbol ("reached from"): enough to explain it without bloating the payload.
ROOTS_PER_SYMBOL = 3
# Places listed for a changed field; "fields" holds every one.
PLACES_PER_FIELD = 5


def changes_payload(
    adapter: GraphStore, repo_path: str, ref: str | None, max_depth: int = 3, most: int | None = CHANGES_MAX_SYMBOLS
) -> dict[str, Any]:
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
    change = read_change(adapter, repo_path, ref)
    changed = change.changed
    found = dependents(adapter, change, depth).merged
    merged = tiers_of(found)
    affected = _affected_rows(merged, {sid: e["roots"] for sid, e in found.items()}, {s["id"] for s in changed})
    return {
        "status": "ok",
        "ref": ref,
        "max_depth": depth,
        "files": graph_files,
        "other_files": other_files,
        "changed": changed[:most],
        "changed_total": len(changed),
        "analysed": len(changed),
        "counts": {t: len(merged[t]) for t in _TIER_ORDER},
        "total": len(affected),
        "truncated": most is not None and len(affected) > most,
        "affected": affected[:most],
        "removed": [x for x in change.removed.listed if x["referenced_by"] or x["rebound"] or x["unclear"]],
        "fields": change.fields,
        "notes": [*change.notes, *(format_changed_field(f, PLACES_PER_FIELD) for f in change.fields)],
    }


def _changed_graph_files(repo_path: str, ref: str | None) -> tuple[list[str], int]:
    """The diff's files the graph can hold, sorted, and how many other files it changed. Raises BadRef."""
    files = _get_changed_files(repo_path, ref)
    program = language_of(Path(repo_path), load_plugins())
    graph_files = sorted(f for f in files if _is_graph_file(f) or program(f) is not None)
    return graph_files, len(files) - len(graph_files)


def _affected_rows(merged: dict[str, list[dict[str, Any]]], root_map: dict[str, set[str]], changed_ids: set[str]) -> list[dict[str, Any]]:
    """Every affected symbol, most severe tier first and in the impact tool's order within a tier, with the changed
    symbols that reach it (the first few by id, and how many)."""
    return [
        {
            **{k: v for k, v in sym.items() if k != "uses"},
            "tier": tier,
            "changed": sym["id"] in changed_ids,
            "roots": sorted(root_map.get(sym["id"], ()))[:ROOTS_PER_SYMBOL],
            "root_count": len(root_map.get(sym["id"], ())),
        }
        for tier in _TIER_ORDER
        for sym in sorted(merged[tier], key=lambda s: (-s["path_confidence"], s["depth"], s["id"]))
    ]
