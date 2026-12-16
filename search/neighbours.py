"""Call neighbours of every symbol, stored with the search indexes so that search can expand without the database.

When an issue names a function, the fix is often in its caller or in what it calls. Search fuses, as one more
list, the one-hop CALLS neighbours (both directions) of the definitions a query names. Measured on SWE-bench
Lite Django localization (LocAgent Acc@k): at n=20, file@1 0.35 -> 0.50 and func@5 0.35 -> 0.45. At n=102 the
effect is within noise (file@1 +0.04, func@5 +0.05, func@10 -0.03, every paired CI crossing zero). It is kept for the
first ranks, which agents read, at 74 ms of build and ~0.1 ms per query on Django. EXTENDS / IMPLEMENTS neighbours
changed nothing, so only CALLS is stored.

The file is a CSR over the positions of ``symbols.json``: ``indptr[i]:indptr[i+1]`` are the neighbour positions of
symbol ``i``. It is loaded into memory as two int32 arrays (Django: 45k symbols).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from pathlib import Path

import numpy as np

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph

NEIGHBOURS_FILE = "neighbours.npz"
_FORMAT = 1


def write_neighbours(graph: KnowledgeGraph, symbol_ids: Sequence[str], path: str | Path) -> int:
    """Write the CALLS neighbours (callers and callees) of each symbol; returns the number of edges kept."""
    pos = {s: i for i, s in enumerate(symbol_ids)}
    pairs: set[tuple[int, int]] = set()
    for e in graph.iter_edges():
        if e.type != EdgeType.CALLS:
            continue
        a, b = pos.get(e.source_id), pos.get(e.target_id)
        if a is None or b is None or a == b:
            continue
        pairs.add((a, b))
        pairs.add((b, a))
    ordered = sorted(pairs)
    indptr = np.zeros(len(symbol_ids) + 1, dtype=np.int64)
    for a, _ in ordered:
        indptr[a + 1] += 1
    np.cumsum(indptr, out=indptr)
    indices = np.array([b for _, b in ordered], dtype=np.int32)
    path = Path(path)
    tmp = path.with_suffix(".tmp.npz")
    np.savez(tmp, format=np.array(_FORMAT), indptr=indptr, indices=indices, count=np.array(len(symbol_ids)))
    os.replace(tmp, path)
    return len(ordered) // 2


def load_neighbours(path: str | Path, symbol_ids: Sequence[str]) -> Callable[[str], list[str]] | None:
    """id -> neighbour ids, or None when the file is missing or was written for another symbol list."""
    try:
        with np.load(path, allow_pickle=False) as data:
            if int(data["format"]) != _FORMAT or int(data["count"]) != len(symbol_ids):
                return None
            indptr, indices = data["indptr"], data["indices"]
    except (OSError, KeyError, ValueError):
        return None
    ids: list[str] = list(symbol_ids)
    pos = {s: i for i, s in enumerate(ids)}

    def neighbours(node_id: str) -> list[str]:
        i = pos.get(node_id)
        if i is None:
            return []
        return [ids[int(j)] for j in indices[indptr[i] : indptr[i + 1]]]

    return neighbours
