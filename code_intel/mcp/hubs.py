"""Small, versioned, revision-local shortcuts for the most frequent graph reads."""

import json
import logging
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

from code_intel.constants import CONSTRUCTOR_INIT, IS_A_NAME, EdgeType, NodeKind
from code_intel.dispatch import Dependent, Dependents, HeldFits
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.impact import _traverse, dependent_weight, is_dependent_edge

_FILE = "hot_graph.json"
# 2: only a direct use is in the first tier (the tiers are stored); 3: a constructor is known by its edge; 4: a function given
# as a value counts; 5: of equally sure edges a call is named before a type use; 6: the walk goes to the end; 7: a call through
# an interface counts for each method that it may run; 8: a direct use names what its links go to; 9: a class is no step to its constructor;
# 10: a direct use is in USE IT DIRECTLY; 11: nobody gets nearer or surer by way of a constant that is only a name
_VERSION = 11
_LIMIT = 8
_MAX_ROWS = 8192


def save_hubs(graph: KnowledgeGraph, directory: Path):
    """Precompute the dependents of the highest fan-in functions and methods, to the end."""
    reverse = defaultdict(dict)
    processes = defaultdict(dict)
    constructs = set()
    for e in graph.iter_edges():
        if e.type == EdgeType.STEP_IN_PROCESS:
            proc = graph.get_node(e.target_id)
            if proc:
                processes[e.source_id][e.target_id] = proc.name
        elif (src := graph.get_node(e.source_id)) and is_dependent_edge(
                e.type.value, src.kind.value, e.target_id.rsplit(":", 1)[-1]):
            # the same rule as the cold query, so a nested def's owner (DEFINES) is in the hub's answer too
            incoming = reverse[e.target_id]
            key = e.source_id, e.type.value
            if key not in incoming or incoming[key] < e.confidence:
                incoming[key] = e.confidence
            if (e.metadata or {}).get("resolution_tier") == CONSTRUCTOR_INIT:
                constructs.add((e.source_id, e.target_id))

    fits = HeldFits.of(graph)
    only_names = {n.id for n in graph.iter_nodes() if IS_A_NAME in (n.metadata or {})}

    def links_into(ids: list[str]) -> Iterator[Dependent]:
        for target in ids:
            for (source, kind), confidence in reverse.get(target, {}).items():
                node = graph.get_node(source)
                yield {
                    "id": source, "name": node.name, "kind": node.kind.value,
                    "file_path": node.file_path, "start_line": node.start_line,
                    "confidence": confidence * dependent_weight(kind),
                    "target_id": target, "via": kind, "is_test": bool(node.is_test),
                    "constructs": (source, target) in constructs, "only_a_name": source in only_names,
                }

    def callers_for(ids):
        found = Dependents()
        found.read(ids, fits, links_into)
        return found.into(ids, once=True)

    candidates = [key for key, incoming in reverse.items() if len(incoming) >= 2
                  and (n := graph.get_node(key)) and n.kind in (NodeKind.FUNCTION, NodeKind.METHOD)]
    hubs = {}
    remaining = _MAX_ROWS
    for key in sorted(candidates, key=lambda k: (-len(reverse[k]), k))[:_LIMIT]:
        tiers = _traverse({key}, None, callers_for)
        size = sum(map(len, tiers.values()))
        if size <= remaining:
            hubs[key] = tiers
            remaining -= size
    data = {"version": _VERSION, "hubs": hubs, "processes": {k: list(v.values()) for k, v in processes.items()}}
    (directory / _FILE).write_text(json.dumps(data, separators=(",", ":")))


def load_hubs(directory: Path):
    """Missing shortcuts on older revisions fall back to ordinary graph queries."""
    file = directory / _FILE
    if file.is_file():
        try:
            data = json.loads(file.read_text())
            if data["version"] == _VERSION:
                return data["hubs"], data["processes"]
        except (KeyError, ValueError, OSError, TypeError):
            logging.getLogger(__name__).warning("Ignoring invalid graph shortcuts at %s", file)
    return {}, None
