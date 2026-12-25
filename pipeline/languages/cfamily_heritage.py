"""C++ heritage (L4): EXTENDS from each class to the classes it derives from, IMPLEMENTS from each method to the
base-class method it overrides, read from the class definitions the graph already holds.

A base is named as written (`class DBImpl : public DB`) and looked up from the derived class's scopes, through
aliases (cfamily_cpp_calls.Members). A method overrides the method of the same name in the nearest base class that
has one, when that name is virtual there or above it (`virtual`, `= 0`), or the method itself says `override` or
`final`. A same-named method that is not virtual hides the base's rather than overriding it, and gets no edge. Of a
base's overloads, the one whose parameters match (cfamily_overloads.py). A destructor overrides the base's
destructor, whatever their names.
"""

from __future__ import annotations

from collections import Counter

from code_intel.constants import EdgeType
from code_intel.graph import nth_base
from code_intel.models import Edge, Node
from pipeline.languages.cfamily_cpp_calls import Members
from pipeline.languages.cfamily_emit import ParsedFile
from pipeline.languages.cfamily_overloads import choose, params

_DESTRUCTOR = "~"


def add_heritage(graph, files: list[ParsedFile]) -> dict[str, int]:
    """Add the EXTENDS and IMPLEMENTS edges of every C++ class; return how many of each."""
    members = Members(graph, files)
    stats: Counter = Counter()
    for cls, node in members.classes.items():
        for nth, base in enumerate(members.layout(cls).bases):
            graph.add_edge(_edge(node.id, members.classes[base].id, EdgeType.EXTENDS, nth))
            stats["extends"] += 1
        for method in members.methods_in.get(cls, []):
            overridden = _overridden(members, cls, method)
            if overridden is not None:
                graph.add_edge(_edge(method.id, overridden.id, EdgeType.IMPLEMENTS))
                stats["overrides"] += 1
    return dict(stats)


def _edge(source: str, target: str, kind: EdgeType, nth: int = 0) -> Edge:
    return Edge(source_id=source, target_id=target, type=kind, metadata={"language": "cpp"} | nth_base(nth))


def _overridden(members: Members, cls: str, method: Node) -> Node | None:
    """The base-class method ``method`` of ``cls`` overrides, or None (none of that name, or one it only hides)."""
    key = _DESTRUCTOR if method.name.startswith("~") else method.name
    declared_here = key in members.layout(cls).virtuals
    for base in _ancestors(members, cls):
        found = _destructors(members, base) if key == _DESTRUCTOR else members.by_qual.get(f"{base}::{key}", [])
        if found:
            if not (declared_here or _virtual_above(members, base, key)):
                return None
            return choose(found, list(params(method.parameters)), "override")[0]
    return None


def _destructors(members: Members, cls: str) -> list[Node]:
    return members.by_qual.get(f"{cls}::~{cls.rsplit('::', 1)[-1]}", [])


def _ancestors(members: Members, cls: str) -> list[str]:
    """A class's base classes, nearest first (breadth first), each once."""
    out, seen, queue = [], {cls}, list(members.layout(cls).bases)
    while queue:
        base = queue.pop(0)
        if base not in seen:
            seen.add(base)
            out.append(base)
            queue.extend(members.layout(base).bases)
    return out


def _virtual_above(members: Members, cls: str, key: str) -> bool:
    """Whether ``key`` is declared virtual in ``cls`` or a class it derives from."""
    return any(key in members.layout(c).virtuals for c in (cls, *_ancestors(members, cls)))
