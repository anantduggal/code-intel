"""Read-only compatibility for snapshots produced before source readers moved out of the build module."""

import pickle
from pathlib import Path
from typing import ClassVar

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.repo_config import find_config

# The graph builder and pipeline from 38c640c are unchanged for unconfigured
# trees. Pin both recipe hashes so later pipeline changes expire this bridge.
# A config could have languages.enabled, which the old review ignored.
_PREDECESSORS = {"933bffef806e": ("49ba3068f1bb",)}


def compatible_versions(version: str, root: Path) -> tuple[str, ...]:
    """Prefer the current cache. Never treat an arbitrary previous tree build as equivalent."""
    if version not in _PREDECESSORS or find_config(root) is not None:
        return (version,)
    return (version, *_PREDECESSORS[version])


class GraphReader(pickle.Unpickler):
    """Reading an older cache entry must not execute a repository-supplied pickle."""

    _types: ClassVar[dict[tuple[str, str], type]] = {
        (cls.__module__, cls.__name__): cls for cls in (KnowledgeGraph, Node, Edge, NodeKind, EdgeType)
    }

    def find_class(self, module: str, name: str) -> type:
        cls = self._types.get((module, name))
        if cls is None:
            raise pickle.UnpicklingError("unexpected class in review snapshot")
        return cls
