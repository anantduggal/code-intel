from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from code_intel.constants import ASIDE_KINDS, CAN_BE_RUN, EdgeType, NodeKind


def is_nested_def(node_id: str, kind: str) -> bool:
    """A def or class inside a def or class (``path:outer.inner:Function``, ``path:outer.Cls:Class``,
    ``path:Outer.Inner:Class``). Its bare name is in scope only inside its owner, so a bare-name lookup ranks it after
    module-level definitions and methods; ``outer.inner`` names it exactly."""
    if kind not in ("Function", "Class") or node_id.count(":") < 2:
        return False
    return "." in node_id.rsplit(":", 2)[1]


def is_unnamed(node_id: str, name: str) -> bool:
    """A function without a name, ``app.get("/x", (c) => ...)``. Its id has the turn among such calls, ``app.get#1``; its name is that call as
    it is written, and nothing else in the code can say it."""
    return node_id.endswith(f":{NodeKind.FUNCTION}") and name not in node_id


class Sealed(type):
    """The class of a class that a stored graph may hold objects of. A pickle can also give a state to the class itself, and
    that would stay in the process; it asks for ``__setstate__`` first, which objects of these classes do not have."""

    def __setstate__(cls, _state: object) -> None:
        raise TypeError(f"a stored graph may not change {cls.__name__} itself")


@dataclass
class Node(metaclass=Sealed):
    """A node in the knowledge graph representing a code entity."""

    id: str  # Composite: {file_path}:{symbol_name}:{kind}
    name: str
    kind: NodeKind
    file_path: str
    start_line: int | None = None
    end_line: int | None = None
    docstring: str | None = None
    size_bytes: int | None = None
    line_count: int | None = None
    # Phase 3: Symbol-specific fields
    qualified_name: str | None = None
    decorators: list[str] | None = None
    parameters: str | None = None  # Raw parameter string e.g. "(self, url: str, timeout: int = 30)"
    is_async: bool | None = None
    is_test: bool | None = None
    source: str | None = None  # Signature+docstring always; full body only for <=10 lines
    metadata: dict[str, Any] | None = None  # Extensible: Pydantic fields, dataclass info, etc.


def is_listed(node: Node) -> bool:
    """Whether search, the list of names and the groups have the node: not what is there for one question only (`ASIDE_KINDS`)."""
    return node.kind not in ASIDE_KINDS


def is_aside(node_id: str) -> bool:
    """Whether it is the id of one of `ASIDE_KINDS`, a field or a variable: nobody calls it, it is read and set."""
    return node_id.rpartition(":")[2] in ASIDE_KINDS


def can_be_run(node_id: str) -> bool:
    """Whether it is the id of one of `CAN_BE_RUN`."""
    return node_id.rpartition(":")[2] in CAN_BE_RUN


def is_variable(node_id: str) -> bool:
    """Whether it is the id of a variable of a module."""
    return node_id.rpartition(":")[2] == NodeKind.VARIABLE


@dataclass
class Edge(metaclass=Sealed):
    """A directed edge in the knowledge graph representing a relationship between code entities."""

    source_id: str
    target_id: str
    type: EdgeType
    confidence: float = 1.0  # 0.0-1.0, defaults to 1.0
    metadata: dict[str, Any] = field(default_factory=dict)


#: How Python writes that a function is read as an attribute (Built-in Functions, property; functools.cached_property), of any module.
_PROPERTY_DECORATORS = frozenset({"property", "cached_property", "getter", "setter", "deleter"})


def is_property(decorators: Iterable[str] | None) -> bool:
    """``@property``, ``@cached_property``, or a property's getter, setter or deleter."""
    return any(d.lstrip("@").split("(")[0].rsplit(".", 1)[-1] in _PROPERTY_DECORATORS for d in decorators or ())
