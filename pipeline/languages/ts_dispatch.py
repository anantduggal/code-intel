"""Which methods a call in TypeScript or JavaScript may run besides the one that it names, by the rule in code_intel/dispatch.py.

``router.add()`` on an interface, an abstract class or a class with code runs the method of the object that is there: its class's own
one or the one that this class inherits. So each method whose place another one takes has the mark, and each that may run for it an
IMPLEMENTS link into it, over several steps too: ``class Late extends Send``, ``class Send extends Job``, ``interface Job extends Task``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping

from code_intel.constants import BASE_ASKED, BASES_GIVEN, MAY_RUN, EdgeType, NodeKind
from code_intel.dispatch import DISPATCHES
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from pipeline.ts_file_walker import is_ts
from pipeline.ts_files import note_prefix
from pipeline.ts_parser import is_declared

#: A method takes the place of another for sure. That no other can is not known, which a link of 1.0 would say: an object literal fits, too.
TAKES_PLACE = 0.9


def link_given_bases(graph: KnowledgeGraph, given: Mapping[str, Iterable[tuple[str, int, str]]], files: Collection[str] | None) -> None:
    """EXTENDS from a class that a function makes, ``(Base) => class extends Base {}``, to each class that a call gives that function. *given*: those
    of the files that were walked, *files*; the others have them noted. A single one is certain, of several each is a possible one."""
    asked: dict[tuple[str, int], list[str]] = defaultdict(list)
    said = {path: list(each) for path, each in given.items() if files is None or path in files}
    for node in graph.iter_nodes():
        about = node.metadata or {}
        if node.kind == NodeKind.CLASS and BASE_ASKED in about:
            asked[about[BASE_ASKED][0], about[BASE_ASKED][1]].append(node.id)
        elif node.kind == NodeKind.FILE and BASES_GIVEN in about and files is not None and node.file_path not in files:
            said[node.file_path] = [(function, index, base) for function, index, base in about[BASES_GIVEN]]
    extends = [e for e in graph.get_edges(edge_type=EdgeType.EXTENDS) if (e.metadata or {}).get("language") == "typescript"]
    graph.remove_edges([e for e in extends if (e.metadata or {}).get("given")])
    written = {(e.source_id, e.target_id) for e in extends if not (e.metadata or {}).get("given")}
    bases: dict[str, set[str]] = defaultdict(set)
    prefix = note_prefix(graph)
    for function, index, stored in (one for each in said.values() for one in each):
        base = stored.removeprefix(prefix)
        for cls in asked.get((function, index), ()):
            if cls != base and graph.get_node(base) is not None:
                bases[cls].add(base)
    for cls, each in sorted(bases.items()):
        metadata = {"is_direct": True, "language": "typescript", "given": True}
        for base in sorted(each):
            if (cls, base) not in written:
                graph.add_edge(Edge(cls, base, EdgeType.EXTENDS, confidence=1.0 if len(each) == 1 else MAY_RUN, metadata=dict(metadata)))


def link_dispatch(graph: KnowledgeGraph) -> None:
    """Derived again from all classes, since an update reads the changed files only and a class of any other may stand between."""
    # Class or interface -> name, and ``get`` or ``set`` -> its method. None that is static: ``Job.make()`` runs that of ``Job``.
    own: dict[str, dict[tuple[str, str | None], str]] = defaultdict(dict)
    for e in graph.get_edges(edge_type=EdgeType.DEFINES):
        node = graph.get_node(e.target_id)
        if node is not None and node.kind == NodeKind.METHOD and node.metadata is not None and is_ts(node):
            node.metadata.pop(DISPATCHES, None)
            if node.name != "constructor" and not node.metadata.get("is_static"):
                own[e.source_id].setdefault((node.name, node.metadata.get("accessor")), node.id)

    links = [(e, e.metadata or {}) for kind in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS) for e in graph.get_edges(edge_type=kind)]
    links = [(e, metadata) for e, metadata in links if metadata.get("language") == "typescript"]
    graph.remove_edges([e for e, metadata in links if not metadata.get("is_direct")])
    direct = [e for e, metadata in links if metadata.get("is_direct")]
    known = {(e.source_id, e.target_id) for e in direct}
    prefix = note_prefix(graph)
    bases, extended, certain = _Bases(prefix), _Bases(prefix), _Bases(prefix)
    for e in direct:
        if not e.source_id.endswith(f":{NodeKind.METHOD}"):
            bases.add(e)
            if e.type == EdgeType.EXTENDS:
                extended.add(e)
            if e.confidence > MAY_RUN:
                certain.add(e)

    found: dict[tuple[str, str], float] = {}
    for cls in sorted(c for c in bases.written.keys() | bases.given.keys() if c.endswith(f":{NodeKind.CLASS}")):
        runs: dict[tuple[str, str | None], str] = {}  # the methods that an object of the class has
        for each in extended.with_all(cls):
            for name, method in own.get(each, {}).items():
                runs.setdefault(name, method)
        line = list(bases.with_all(cls))
        sure = set(line) if not bases.is_open else set(certain.with_all(cls))
        for base in line:
            for name, method in own.get(base, {}).items():
                run = runs.get(name, method)
                if run != method and (run, method) not in known and not is_declared(graph.get_node(run)):
                    found[run, method] = max(found.get((run, method), 0.0), TAKES_PLACE if base in sure else MAY_RUN)
    for (run, method), confidence in found.items():
        more = {} if is_declared(graph.get_node(method)) else {"replaces_code": True}
        metadata = {"is_direct": False, "language": "typescript", **more}
        graph.add_edge(Edge(run, method, EdgeType.IMPLEMENTS, confidence=confidence, metadata=metadata))
    known |= found.keys()

    replaced = {method for _, method in known}
    for method in (m for methods in own.values() for m in methods.values() if m in replaced):
        node = graph.get_node(method)
        if node is not None and node.metadata is not None:
            node.metadata[DISPATCHES] = method


class _Bases:
    """What classes are built on, one step each."""

    def __init__(self, prefix: str) -> None:
        self.prefix = prefix
        self.written: dict[str, list[tuple[str, list[str]]]] = defaultdict(
            list
        )  # class -> each base, and what that stands on in this place
        self.given: dict[str, list[str]] = defaultdict(list)  # class that a function makes -> each one that a call gives it to extend
        self.is_open = False  # whether one of them is only possible

    def add(self, link: Edge) -> None:
        about = link.metadata or {}
        if about.get("given"):
            self.given[link.source_id].append(link.target_id)
            self.is_open |= link.confidence <= MAY_RUN
        else:
            on = [base.removeprefix(self.prefix) for base in about.get("on", ())]
            self.written[link.source_id].append((link.target_id, on))

    def with_all(self, cls: str) -> Iterator[str]:
        """A class and all that it is built on, the nearest first. ``class Dog extends walks(Animal)`` stands on the class of ``walks`` and on Animal,
        whatever other calls give to ``walks``."""
        told = {cls: False}  # each class -> whether it is known in this place what it was given
        todo = [cls]
        for each in todo:
            yield each
            line = [(base, True) for target, on in self.written.get(each, ()) for base in (target, *on)[: len(on)]]
            line += [((target, *on)[-1], False) for target, on in self.written.get(each, ())]
            line += [(base, False) for base in self.given.get(each, ()) if not told[each]]
            for base, is_told in line:
                if base not in told:
                    told[base] = is_told
                    todo.append(base)
