"""The lines that a change breaks, as ``diff-impact`` judges them, for a review: its graph is in memory, and that judge asks a stored one."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.impact import _TIER_WILL_BREAK
from code_intel.pr.change_impact import change_of, dependents
from code_intel.review.linemap import Diff


@dataclass(frozen=True)
class Broken:
    path: str
    line: int
    of: str  # the id of what is altered
    why: str
    is_sure: bool = True


def broken_lines(graph: KnowledgeGraph, repo: Path, diff: Diff, own: Path | None = None) -> list[Broken]:
    """Of what stands and is another thing now. What is gone is asked by its name (:mod:`code_intel.review.ways.relying`). *own*: a folder of the caller's that goes when
    the caller is through, for the database that is made here; who is ended in the middle leaves nothing behind then."""
    with TemporaryDirectory(prefix="code-intel-judge-", dir=own) as folder, GraphStore(Path(folder) / "graph.db") as store:
        store.init_db()
        store.bulk_load(graph)
        change = change_of(store, repo, diff, with_fields_named=False)
        found = []
        for entry in dependents(store, change, 1).merged.values():
            row = entry["sym"]
            if entry["tier"] != _TIER_WILL_BREAK or not row["file_path"]:
                continue
            for seed, why in entry["why"].get(_TIER_WILL_BREAK, {}).items():
                if seed in change.removed.nodes:
                    continue
                at = change.judge.breaks_at(seed, row) if change.judge is not None else {}
                if not at:
                    at = {place[0]: why for place in row.get("called_at", ()) if place[0]} or {row["start_line"] or 1: why}
                found += [Broken(row["file_path"], line, seed, said) for line, said in at.items()]
    return found
