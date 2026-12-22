"""The class a bare name means at a place in a Python file, by Python's own scoping rules.

A file can hold many classes of one name (each test method its own ``Parent``), so (file, name) does not say which one
``class Child(Parent)`` extends. Node ids do say where each class lives (``path:Tests.test_one.Parent:Class``), so the
scopes around a node are the prefixes of its qualified name. The answer never depends on the order of the graph's nodes.
"""

from __future__ import annotations

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.py_declared_types import with_names


def class_in_scope(
    graph: KnowledgeGraph, user: Node, name: str, imported: str | None, *, import_binds: bool, runs_in_order: bool
) -> str | None:
    """The class ``name`` means where ``user`` (a class, function or method) is defined, else ``imported``, the node the
    file's imports bind to it. ``import_binds``: whether an import binds it at all (one from outside the repository
    has no node of that name).

    The scope ``user`` is written in comes first, then each function around it, then the module. A class body is seen
    only by what is written directly in it: a method does not see its class's nested classes by bare name.

    ``runs_in_order``: the name is read when the statement runs, as a base class is. A class defined further down is
    then not bound yet (``class Meta(Meta)`` extends the outer Meta; ``class Form(Form)`` the imported one), unless a
    function stands between the two, since it is called later. An annotation may name a later class.

    ``user``'s own id comes back when the name can only mean an earlier definition that shares it (a class redefined
    in one scope is one node).
    """
    path, qualified, _ = user.id.rsplit(":", 2)
    owners = qualified.split(".")[:-1]
    for depth in range(len(owners), -1, -1):
        owner = ".".join(owners[:depth])
        in_class_body = bool(owner) and graph.get_node(f"{path}:{owner}:{NodeKind.CLASS}") is not None
        if in_class_body and depth < len(owners):
            continue
        found = graph.get_node(f"{path}:{f'{owner}.{name}' if owner else name}:{NodeKind.CLASS}")
        if found is not None:
            unbound = runs_in_order and (found.start_line or 0) >= (user.start_line or 0)
            if not unbound or (owner and not in_class_body):
                return found.id
            if not owner:
                return imported if import_binds else found.id
        if owner and not in_class_body:
            runs_in_order = False  # the scopes outside a function are complete when it is called
    return imported


def names_in_full(graph: KnowledgeGraph, text: str, user: Node, *, inside: bool = False) -> str:
    """Type text with each class in it that is not the module's own written in full, as read where ``user`` is defined
    or, with ``inside``, in its body: ``Item`` is ``Cart.Item`` in the signature of a method of ``Cart``."""
    if inside:
        path, qualified, kind = user.id.rsplit(":", 2)
        user = Node(id=f"{path}:{qualified}.<locals>.:{kind}", name="", kind=user.kind, file_path=user.file_path)

    def full(name: str) -> str:
        seen = class_in_scope(graph, user, name, None, import_binds=False, runs_in_order=False)
        return seen.rsplit(":", 2)[1] if seen is not None else name

    return with_names(text, full)
