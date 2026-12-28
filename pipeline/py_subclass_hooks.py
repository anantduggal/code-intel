"""The inherited Python hook that runs when a class statement creates a class."""

from __future__ import annotations

import functools
from dataclasses import replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from code_intel.constants import MAY_RUN, SUBCLASS_HOOK, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from pipeline.languages.of_file import is_python
from pipeline.py_declared_types import typing_only_lines

if TYPE_CHECKING:
    from pipeline.call_tracer import _ClassResolver


def link_subclass_hooks(graph: KnowledgeGraph, classes: _ClassResolver) -> None:
    """Defining a Python class runs the first inherited __init_subclass__ in its method resolution order."""
    name = "__init_subclass__"
    if not any(member == name for _, member in classes.methods):
        return
    functions = {
        (node.file_path, node.start_line): node.id
        for node in graph.iter_nodes()
        if node.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and is_python(node)
    }
    typing_lines: dict[str, list[range]] = {}
    for node in graph.iter_nodes():
        if node.kind != NodeKind.CLASS or not is_python(node) or not node.start_line:
            continue
        method_ids, unsure = classes.ways.answers(functools.partial(_inherited_hook, classes, node.id, name))
        hooks = [mid for mid in method_ids if mid is not None]
        if not hooks:
            continue
        if node.file_path not in typing_lines:
            tree = classes.tree(node.file_path)
            typing_lines[node.file_path] = typing_only_lines(tree) if tree is not None else []
        if any(node.start_line in lines for lines in typing_lines[node.file_path]):
            continue
        statement = classes.statement(node)
        if statement is None:
            continue
        # A class body executes when its enclosing class statement runs, not when an instance is made.
        owner = statement.parent
        while owner is not None and owner.type not in ("function_definition", "module"):
            owner = owner.parent
        if owner is None:
            continue
        caller = (
            functions.get((node.file_path, owner.start_point[0] + 1))
            if owner.type == "function_definition"
            else f"{node.file_path}:{PurePosixPath(node.file_path).name}:{NodeKind.FILE}"
        )
        if caller is None or graph.get_node(caller) is None:
            continue
        # A base outside the graph can contribute a hook or a metaclass. A custom metaclass can skip type.__new__.
        unknown_type = any(
            any(None in options for options, _ in classes._bases(cid))
            or any(base.split("=", 1)[0].strip() == "metaclass" for base in (parent.metadata or {}).get("base_classes", ()))
            for cid in classes.lineage(node.id)
            if (parent := graph.get_node(cid)) is not None
        )
        for mid in hooks:
            edge = Edge(
                source_id=caller,
                target_id=mid,
                type=EdgeType.CALLS,
                metadata={"derived": True, "resolution_tier": SUBCLASS_HOOK, "call_line": node.start_line},
            )
            graph.add_edge(replace(edge, confidence=MAY_RUN) if unsure or unknown_type else edge)


def _inherited_hook(classes: _ClassResolver, class_id: str, name: str) -> str | None:
    def defined_by(cid: str) -> str | None:
        if cid == class_id:
            return None
        method = classes._there(classes.methods.get((cid, name)))
        if method is not None:
            return method
        # A class attribute of this name stops lookup even when it is not a method.
        node = classes.graph.get_node(cid)
        return cid if node is not None and classes._binds(node, name) else None

    found = classes._nearest(class_id, defined_by)
    return found if found is not None and found.endswith(f":{NodeKind.METHOD}") else None
