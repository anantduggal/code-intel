"""Which methods a call in TypeScript or JavaScript may run besides the one that it names, by the rule in code_intel/dispatch.py.

``router.add()`` on an interface, an abstract class or a class with code runs the method of the object that is there: its class's own
one or the one that this class inherits. So each method whose place another one takes has the mark, and each that may run for it an
IMPLEMENTS link into it, over several steps too: ``class Late extends Send``, ``class Send extends Job``, ``interface Job extends Task``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator

from code_intel.constants import EdgeType, NodeKind
from code_intel.dispatch import DISPATCHES
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from pipeline.ts_file_walker import is_ts_path
from pipeline.ts_parser import is_declared

#: A method takes the place of another for sure. That no other can is not known, which a link of 1.0 would say: an object literal fits, too.
TAKES_PLACE = 0.9


def link_dispatch(graph: KnowledgeGraph) -> None:
    """Derived again from all classes, since an update reads the changed files only and a class of any other may stand between."""
    # Class or interface -> name, and ``get`` or ``set`` -> its method. None that is static: ``Job.make()`` runs that of ``Job``.
    own: dict[str, dict[tuple[str, str | None], str]] = defaultdict(dict)
    for e in graph.get_edges(edge_type=EdgeType.DEFINES):
        node = graph.get_node(e.target_id)
        if node is not None and node.kind == NodeKind.METHOD and node.metadata is not None and is_ts_path(node.file_path):
            node.metadata.pop(DISPATCHES, None)
            if node.name != "constructor" and not node.metadata.get("is_static"):
                own[e.source_id].setdefault((node.name, node.metadata.get("accessor")), node.id)

    links = [(e, e.metadata or {}) for kind in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS) for e in graph.get_edges(edge_type=kind)]
    links = [(e, metadata) for e, metadata in links if metadata.get("language") == "typescript"]
    graph.remove_edges([e for e, metadata in links if not metadata.get("is_direct")])
    direct = [e for e, metadata in links if metadata.get("is_direct")]
    known = {(e.source_id, e.target_id) for e in direct}
    bases: dict[str, list[str]] = defaultdict(list)
    extended: dict[str, list[str]] = defaultdict(list)
    for e in direct:
        if not e.source_id.endswith(f":{NodeKind.METHOD}"):
            bases[e.source_id].append(e.target_id)
            if e.type == EdgeType.EXTENDS:
                extended[e.source_id].append(e.target_id)

    for cls in sorted(c for c in bases if c.endswith(f":{NodeKind.CLASS}")):
        runs: dict[tuple[str, str | None], str] = {}  # the methods that an object of the class has
        for each in _with_all(cls, extended):
            for name, method in own.get(each, {}).items():
                runs.setdefault(name, method)
        for base in _with_all(cls, bases):
            for name, method in own.get(base, {}).items():
                run = runs.get(name, method)
                if run != method and (run, method) not in known and not is_declared(graph.get_node(run)):
                    known.add((run, method))
                    more = {} if is_declared(graph.get_node(method)) else {"replaces_code": True}
                    metadata = {"is_direct": False, "language": "typescript", **more}
                    graph.add_edge(Edge(run, method, EdgeType.IMPLEMENTS, confidence=TAKES_PLACE, metadata=metadata))

    replaced = {method for _, method in known}
    for method in (m for methods in own.values() for m in methods.values() if m in replaced):
        node = graph.get_node(method)
        if node is not None and node.metadata is not None:
            node.metadata[DISPATCHES] = method


def _with_all(cls: str, bases: dict[str, list[str]]) -> Iterator[str]:
    """A class and all that it is built on, the nearest first."""
    line = dict.fromkeys([cls])
    todo = [cls]
    for each in todo:
        yield each
        new = [base for base in bases.get(each, ()) if base not in line]
        line.update(dict.fromkeys(new))
        todo += new
