"""What an npm package gives its users: TypeScript and JavaScript that is alive although nothing in the repository uses it.

Whoever installs a package reaches it through the files that its ``package.json`` names (Node.js, "Packages": ``exports``, else
``main``; TypeScript, "Modules - Reference": ``types``). These are often compiled and not in the repository, so each is led back to
its source (``ts_modules.ModuleResolver.public_entries``).

- What such a file exports, its own or passed on from other files, by name or by ``export *``, is a root: ``metadata["dead_code_root"]``,
  as Rust's public API has (decision 0060).
- A user also gets objects: what a function returns, an element of a list, what a callback is handed. Each was made by code of the
  package that runs. So in every file that an entry leads to, a class keeps its members alive as long as it is alive itself, but for the
  private ones, and an object its functions: ``metadata["dead_code_refs"]`` on the class, as Go's types have. Nobody has to follow the
  way of an object to its user. It keeps the class that it is built on alive, too. A class that nothing makes keeps nothing alive.

A package that says ``"private": true`` cannot be published, and one that names no entry gives nothing. What no entry leads to is judged
like any other code.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection
from typing import TYPE_CHECKING, Any

from code_intel.constants import EdgeType, NodeKind
from pipeline import repo_files
from pipeline.languages.ts_calls import Module, _text, _unwrap

if TYPE_CHECKING:
    from code_intel.graph import KnowledgeGraph
    from code_intel.models import Node
    from pipeline.languages.ts_calls import TsCallTracer

ROOT, KEEPS = "dead_code_root", "dead_code_refs"
GIVEN = "alive_public_api: given to the users of "


@repo_files.ts_import_lookup
def mark_public_api(tracer: TsCallTracer) -> int:
    """Mark what the packages of the repository give their users, in place of the marks that are there. Returns how many."""
    graph = tracer.graph
    for nodes in tracer.nodes_by_file.values():  # the other languages' marks are their own
        for node in nodes:
            _set_marks(node, None, ())
    given: dict[str, str] = {}
    entries: set[str] = set()
    for home, name in tracer.resolver.publishable():
        paths = [f"frontend/{path}" for path in tracer.resolver.public_entries(home, _named_sources(tracer, home))]
        entries.update(paths)
        for node_id in _exported(tracer, paths):
            given.setdefault(node_id, GIVEN + name)
    keeps: dict[str, set[str]] = defaultdict(set)
    for path in _led_to(entries, _imports(graph)):
        for node in tracer.nodes_by_file.get(path, ()):
            if (owner := _owner(node)) is not None:
                keeps[owner].add(node.id)
            if (node.metadata or {}).get("has_base"):
                keeps[node.id].update(_bases(tracer, node))
    for node_id in given.keys() | keeps.keys():
        if (node := graph.get_node(node_id)) is not None:
            _set_marks(node, given.get(node_id), keeps.get(node_id, ()))
    return len(given)


def take_over_marks(graph: KnowledgeGraph, done: KnowledgeGraph) -> None:
    """For an update, which takes only the files that it did again from ``done``: the marks of all others."""
    for node in graph.iter_nodes():
        new = done.get_node(node.id)
        if new is not None and new is not node and node.kind != NodeKind.FILE:
            meta = new.metadata or {}
            _set_marks(node, meta[ROOT] if _is_given(meta) else None, meta.get(KEEPS, ()))


def _set_marks(node: Node, given: str | None, keeps: Collection[str]) -> None:
    """Of a definition. File imports are resolved by liveness analysis. A root for another reason stays."""
    if node.kind == NodeKind.FILE:
        return
    meta = {key: held for key, held in (node.metadata or {}).items() if key != KEEPS}
    if _is_given(meta):
        del meta[ROOT]
    if given is not None:
        meta.setdefault(ROOT, given)
    if keeps:
        meta[KEEPS] = sorted(keeps)
    if meta != (node.metadata or {}):
        node.metadata = meta


def _is_given(metadata: dict[str, Any]) -> bool:
    return str(metadata.get(ROOT, "")).startswith(GIVEN)


def _owner(node: Node) -> str | None:
    """The class of a member that others can use, or what holds the object that a function stands in."""
    meta = node.metadata or {}
    if node.kind == NodeKind.METHOD:
        return None if meta.get("private") else f"{node.id.removesuffix(f'.{node.name}:{node.kind}')}:{NodeKind.CLASS}"
    return meta.get("nested_in") if meta.get("member") else None


def _bases(tracer: TsCallTracer, cls: Node) -> set[str]:
    """The classes that one is built on: ``Base``, ``ns.Base``, ``Base`` of ``Mixin(Base)``, and what a variable holds of these, each found
    as a call on it would."""
    info = tracer.class_of(cls.id)
    found: set[str | None] = set()
    seen: set[tuple[str, int]] = set()
    todo = [(info.module, info.heritage)] if info is not None and info.heritage is not None else []
    while todo:
        m, name = todo.pop()
        if name is None or (m.path, name.start_byte) in seen:
            continue
        seen.add((m.path, name.start_byte))
        scope = tracer.scope_of(m, name) if name.type == "identifier" else None
        bound = tracer.bind_reference(m, name) if scope is None else None
        if scope is not None:  # a class of the function around
            found.add(m.nested.get((tracer.bound_in(m, scope)[_text(name)], _text(name))))
        elif bound is not None and bound[0] == "local":
            _, at, there = tracer.held_by(bound)
            found.add(at.classes[there].node_id if there in at.classes else None)
            todo.append((at, at.variables.get(there, (None, None))[1]))
        else:
            todo += [(m, child) for child in name.named_children]
    return {node_id for node_id in found if node_id is not None and node_id != cls.id}


def _imports(graph: KnowledgeGraph) -> dict[str, set[str]]:
    """File -> the files that it imports."""
    imports: dict[str, set[str]] = defaultdict(set)
    for edge in graph.get_edges(edge_type=EdgeType.IMPORTS):
        source, target = graph.get_node(edge.source_id), graph.get_node(edge.target_id)
        if source is not None and target is not None:
            imports[source.file_path].add(target.file_path)
    return imports


def _led_to(entries: set[str], imports: dict[str, set[str]]) -> list[str]:
    """The entries, and each file that one of them imports, however far."""
    found, todo = set(entries), list(entries)
    while todo:
        new = imports[todo.pop()] - found
        found |= new
        todo += new
    return sorted(found)


def _exported(tracer: TsCallTracer, paths: list[str]) -> set[str]:
    """The symbols that these files export; ``export *`` passes no default on."""
    given: set[str] = set()
    seen: set[tuple[str, bool]] = set()
    todo = [(module, False) for path in paths if (module := tracer.module(path)) is not None]
    while todo:
        m, by_star = todo.pop()
        if (m.path, by_star) in seen:
            continue
        seen.add((m.path, by_star))
        found = [tracer.resolve_export(m, name) for name in m.exports if name != "default" or not by_star]
        todo += [(t, True) for spec in m.stars if (t := tracer.target(m, spec)) is not None]
        found += [tracer.bind_module_name(m, name) for name in _names_given_whole(m)]
        todo += [(t, False) for spec in _modules_given_whole(m) if (t := tracer.target(m, spec, "require")) is not None]
        for binding in found:
            if binding is not None and binding[0] == "ns":
                todo.append((binding[1], False))
            elif binding is not None and binding[0] == "local":
                for _, module, name in {binding, tracer.held_by(binding)}:  # ``export const add = insert``
                    own = module.decls.get(name)
                    given.update(node_id for node_id in (own, tracer.constant_of.get(own or "")) if node_id is not None)
    return given


def _named_sources(tracer: TsCallTracer, home: str) -> list[tuple[str | None, str]]:
    """The source files that a package's own build settings name: (the key that one stands under, file), as in ``entry: {index:
    "src/index.ts"}``. Its settings are the ``*.config.*`` files beside its package.json, and the commands in there."""
    found: list[tuple[str | None, str]] = [(None, path) for path in tracer.resolver.sources_in_scripts(home)]
    for path in tracer.resolver.config_files(home):
        module = tracer.module(f"frontend/{path}")
        stack = [module.tree.root_node] if module is not None else []
        while stack:
            node = stack.pop()
            stack.extend(node.named_children)
            if node.type != "string" or (source := tracer.resolver.source_named(home, _text(node).strip("'\"`"))) is None:
                continue
            pair = node.parent
            key = pair.child_by_field_name("key") if pair is not None and pair.type == "pair" else None
            found.append((_text(key).strip("'\"`") if key is not None else None, source))
    return found


def _names_given_whole(m: Module) -> list[str]:
    """The names of the module that ``module.exports = ...``, ``exports.name = ...`` and ``export = ...`` give away."""
    names: list[str] = []
    for value in _values_given_whole(m):
        if value.type == "identifier":
            names.append(_text(value))
        elif value.type == "object":
            for part in value.named_children:
                held = part.child_by_field_name("value") if part.type == "pair" else part
                if held is not None and held.type in ("identifier", "shorthand_property_identifier"):
                    names.append(_text(held))
    return names


def _modules_given_whole(m: Module) -> list[str]:
    """``module.exports = require("./lib")``: the modules that are passed on whole."""
    found = []
    for value in _values_given_whole(m):
        function = value.child_by_field_name("function") if value.type == "call_expression" else None
        if function is not None and _text(function) == "require" and not m.own_require:
            given = value.child_by_field_name("arguments").named_children
            found += [_text(given[0]).strip("'\"`")] if given and given[0].type == "string" else []
    return found


def _values_given_whole(m: Module) -> list[Any]:
    found = []
    for statement in m.tree.root_node.named_children:
        if statement.type == "export_statement" and any(child.type == "=" for child in statement.children):  # TypeScript's own form
            found += [value for child in statement.named_children if (value := _unwrap(child)) is not None]
        at = (
            statement.named_children[0] if statement.type == "expression_statement" and statement.named_children and not m.has_esm else None
        )
        while at is not None and at.type == "assignment_expression":
            target, value = _text(at.child_by_field_name("left")), at.child_by_field_name("right")
            if target.split(".")[0] == "exports" or target.startswith("module.exports"):
                last = value
                while last is not None and last.type == "assignment_expression":  # ``exports = module.exports = make``
                    last = last.child_by_field_name("right")
                if (last := _unwrap(last)) is not None:
                    found.append(last)
            at = value
    return found
