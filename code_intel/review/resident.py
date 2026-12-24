"""Immutable per-commit review inputs. The owner keeps the SnapshotBuilder open for their lifetime."""

from __future__ import annotations

from dataclasses import replace

from code_intel.advanced.graphview import MemoryView
from code_intel.review.checks import Index
from code_intel.review.drift import SiblingIndex
from code_intel.review.snapshot import WORKTREE, Snapshot


class PreparedSide:
    """One committed side of any number of reviews. No diff, findings or selected tests are retained."""

    def __init__(self, snapshot: Snapshot):
        if not snapshot.sha or snapshot.sha == WORKTREE:
            raise ValueError("a resident review requires a committed snapshot")
        index = Index.of(snapshot)
        # The review uses every call site. Test selection needs the GraphView's distinct, best edges.
        index._view = MemoryView(snapshot.graph)
        index.hub_threshold()
        SiblingIndex.of(index)
        self._index = index

    def for_revision(self, sha: str) -> Index:
        """Share only graph lookups. Scratch lines, parsed calls and selector state belong to one request."""
        snap = self._index.snap
        if sha != snap.sha or not snap.root.parent.is_dir():  # the side's own folder is there only where its graph was built
            raise ValueError("review side is stale or its snapshot has expired")
        return replace(self._index, snap=replace(snap, _lines={}), _calls_ast={}, _selected={})


def index_for(side: Snapshot | PreparedSide, sha: str) -> Index:
    """Synthetic and working-tree reviews always take the ordinary one-shot path."""
    return side.for_revision(sha) if isinstance(side, PreparedSide) else Index.of(side)
