"""Resolve the converter a Click command registers through a typed parameter."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import TypedDict

from tree_sitter import Node as SyntaxNode

from code_intel.constants import TYPING_ONLY, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.frameworks import pyast, pynotes
from pipeline.frameworks.context import FrameworkCtx, local_name
from pipeline.frameworks.pyindex import PyIndex, py_index
from pipeline.frameworks.pynotes import PyFile, Said
from pipeline.py_declared_types import names_set_by, scope_statements

TIER = "click_parameter_conversion"
_GROUPS = {"click": {"Group", "CommandCollection", "MultiCommand"}, "flask": {"AppGroup", "FlaskGroup"}}
_WITH_A_GROUP = {"Flask", "Blueprint"}  # their ``cli`` is a Click group

# Public ParamType classes in click/types.py with ParamType.__call__; verified against the installed Click in the tests.
_CLICK_TYPES = {
    "ParamType",
    "CompositeParamType",
    "FuncParamType",
    "UnprocessedParamType",
    "StringParamType",
    "Choice",
    "DateTime",
    "IntParamType",
    "IntRange",
    "FloatParamType",
    "FloatRange",
    "BoolParamType",
    "UUIDParameterType",
    "File",
    "Path",
    "Tuple",
}
_PARAMETERS = {"argument", "option"}


class _Assignment(TypedDict):
    at: int
    value: Said


@dataclass(frozen=True)
class _Value:
    path: str
    scope: str
    at: int | None
    value: Node | Said


def link_click_parameters(graph: KnowledgeGraph, ctx: FrameworkCtx) -> int:
    graph.remove_edges([edge for edge in graph.get_edges(EdgeType.CALLS) if edge.metadata.get("resolution_tier") == TIER])
    index = py_index(ctx)
    added = 0
    for path in ctx.files("python"):
        if not index.imports_any(path, {"click"}):
            continue
        click_type = index.resolve_absolute("click.ParamType", path)
        click_call = index.inherited_members(click_type).get("__call__") if click_type is not None else None
        for owner, decorators, expression, at, line in ctx.note(path, _parameter_sites):
            if not any(_makes_a_command(index, path, owner, dec) for dec in decorators):
                continue
            registration = _read_value(index, _Value(path, owner.rpartition(".")[0], at, expression))
            option = registration.value
            if isinstance(option, Node) or not option or option[0] != "call" or len(option) < 4:
                continue
            if _click_name(index, registration.path, option[1]) not in _PARAMETERS:
                continue
            command = ctx.symbol(path, owner)
            if command is None:
                continue
            converter = _Value(registration.path, registration.scope, registration.at, option[3])
            for cls in _converter_classes(index, converter):
                if not any(
                    base == click_type
                    or any(
                        _click_name(index, base.file_path, name).removeprefix("types.") in _CLICK_TYPES for _, name in ctx.base_refs(base)
                    )
                    for base in index.lineage(cls)
                ):
                    continue
                methods = index.inherited_members(cls)
                target, callable_method = methods.get("convert"), methods.get("__call__")
                if (
                    target is None
                    or (callable_method is not None and callable_method != click_call)
                    or TYPING_ONLY in (target.metadata or {})
                ):
                    continue
                graph.add_edge(
                    Edge(
                        source_id=command.id,
                        target_id=target.id,
                        type=EdgeType.CALLS,
                        confidence=0.9,
                        metadata={"resolution_tier": TIER, "call_line": line, "call_type": "framework_callback"},
                    )
                )
                added += 1
    return added


def _converter_classes(index: PyIndex, expression: _Value, depth: int = 6) -> Iterator[Node]:
    if depth <= 0:
        return
    converter = _read_value(index, expression)
    value = converter.value
    if isinstance(value, Node) or not value:
        return
    if value[0] == "sequence_call" and _click_name(index, converter.path, value[1]).removeprefix("types.") == "Tuple":
        for item in value[2]:
            yield from _converter_classes(index, _Value(converter.path, converter.scope, converter.at, item), depth - 1)
    elif cls := _converter_class(index, converter.path, converter.scope, value):
        yield cls


def _converter_class(index: PyIndex, path: str, scope: str, value: Said) -> Node | None:
    if not value or value[0] not in {"call", "sequence_call"} or not value[1]:
        return None
    name = value[1]
    while scope:
        if (found := index.ctx.symbol(path, f"{scope}.{name}")) is not None:
            return found if found.kind == NodeKind.CLASS else None
        scope = scope.rpartition(".")[0]
    found = index.resolve(path, name)
    return found if found is not None and found.kind == NodeKind.CLASS else None


def _read_value(index: PyIndex, expression: _Value) -> _Value:
    """Follow a name to its value and keep where and when that value was evaluated."""
    for _ in range(6):
        value = expression.value
        if isinstance(value, Node) or not value or value[0] != "name":
            return expression
        expression = _value(index, expression.path, expression.scope, value[1], expression.at)
    return _Value(expression.path, expression.scope, expression.at, None)


def _makes_a_command(index: PyIndex, path: str, owner: str, decorator: str, depth: int = 6) -> bool:
    """``@click.command()``, or ``@cli.command()`` where ``cli`` is a Click group: the name of the method alone says nothing."""
    if _click_name(index, path, decorator) in {"command", "group"}:
        return True
    holder, _, method = decorator.rpartition(".")
    return method in {"command", "group"} and _is_group(index, path, owner.rpartition(".")[0], holder, depth)


def _is_group(index: PyIndex, path: str, scope: str, name: str, depth: int, at: int | None = None) -> bool:
    """Whether a name in this scope is what ``@click.group()`` made of a function, or an object of a group class."""
    if not name or depth < 0:
        return False
    app, _, attribute = name.rpartition(".")
    if attribute == "cli" and app:
        held = _read_value(index, _Value(path, scope, at, ["name", app]))
        file, value = held.path, held.value
        if (
            not isinstance(value, Node)
            and value
            and value[0] in {"call", "sequence_call"}
            and _package_name(index, file, value[1] or "", "flask") in _WITH_A_GROUP
        ):
            return True
    held = _value(index, path, scope, name, at)
    file, value = held.path, held.value
    if isinstance(value, Node):
        local = local_name(value)
        made_by = index.ctx.note(file, _decorators).get(local, ())
        return any(_makes_a_group(index, file, local, decorator, cls, depth - 1) for decorator, cls in made_by)
    if value and value[0] == "name":
        return _is_group(index, file, held.scope, value[1], depth - 1, held.at)
    return bool(value) and value[0] in {"call", "sequence_call"} and bool(value[1]) and _is_group_class(index, file, value[1])


def _makes_a_group(index: PyIndex, path: str, owner: str, decorator: str, cls: str | None, depth: int) -> bool:
    if not _makes_a_command(index, path, owner, decorator, depth):
        return False
    kind = _click_name(index, path, decorator) or decorator.rpartition(".")[2]
    return kind == "group" or (cls is not None and _is_group_class(index, path, cls))


def _value(index: PyIndex, path: str, scope: str, name: str, at: int | None, depth: int = 6) -> _Value:
    """Find the last assignment already evaluated, or the function or import that supplies this name."""
    head = name.partition(".")[0]
    scopes = index.ctx.note(path, _scoped_assignments)
    while True:
        assignments = scopes.get(scope, {}).get(head, ())
        row = next((one for one in reversed(assignments) if at is None or one["at"] < at), None)
        if row is not None:
            return _Value(path, scope, row["at"], row["value"] if head == name else None)
        if not scope:
            break
        if (found := index.ctx.symbol(path, f"{scope}.{name}", (NodeKind.FUNCTION, NodeKind.METHOD))) is not None:
            return _Value(path, scope, at, found)
        scope = scope.rpartition(".")[0]
    node = index.resolve(path, name)
    if node is not None and node.kind in (NodeKind.FUNCTION, NodeKind.METHOD):
        return _Value(node.file_path, "", None, node)
    resolved = index.resolve_module_attr(path, name)
    if resolved is not None and resolved[0] != path and depth > 0:
        file, variable = resolved
        return _value(index, file, "", variable, None, depth - 1)
    return _Value(path, scope, at, None)


def _is_group_class(index: PyIndex, path: str, written: str) -> bool:
    if any(_package_name(index, path, written, package) in names for package, names in _GROUPS.items()):
        return True
    cls = index.resolve(path, written)
    return cls is not None and any(
        _package_name(index, base.file_path, name, package) in names
        for base in (index.lineage(cls) if cls.kind == NodeKind.CLASS else ())
        for _, name in index.ctx.base_refs(base)
        for package, names in _GROUPS.items()
    )


def _click_name(index: PyIndex, path: str, written: str) -> str:
    return _package_name(index, path, written, "click")


def _package_name(index: PyIndex, path: str, written: str, package: str) -> str:
    """The name that a package itself gives to what is written: ``command`` for ``click.command`` and for an alias of it."""
    head, _, tail = written.partition(".")
    imported = index.imports(path).get(head)
    if imported is None or imported.module.partition(".")[0] != package:
        return ""
    return ".".join(part for part in (imported.attr, tail) if part)


def _expression(node: SyntaxNode | None, depth: int = 6) -> Said:
    if depth <= 0:
        return None
    value = pynotes.said(node)
    call = pyast.as_call(node)
    if value and call is not None and call.func:
        if "type" in call.kwargs:
            value.append(_expression(call.kwargs["type"], depth - 1))
        elif len(call.args) == 1 and call.args[0].type in {"list", "tuple"}:
            return ["sequence_call", call.func, [_expression(item, depth - 1) for item in call.args[0].named_children]]
    return value


def _scoped_assignments(file: PyFile) -> dict[str, dict[str, list[_Assignment]]]:
    out: dict[str, dict[str, list[_Assignment]]] = {}
    if not file.has(b"=", b"(") or (root := file.root) is None:
        return out

    def remember(scope: str, at: int, name: str, value: Said) -> None:
        out.setdefault(scope, {}).setdefault(name, []).append({"at": at, "value": value})

    for name, taken in pynotes.parameters(file).items():
        for function, _, annotated in taken:
            remember(function, -1, name, ["call", annotated, False] if annotated else None)

    def assignments(scope: str, body: SyntaxNode) -> None:
        for statement, direct in scope_statements(body):
            for name, binding in names_set_by(statement):
                value = binding.child_by_field_name("right")
                if value is not None:
                    # A conditional write makes the current value ambiguous until a direct write replaces it.
                    remember(scope, binding.start_byte, name, _expression(value) if direct else None)

    assignments("", root)
    for d in pyast.iter_definitions(root, functions=True):
        body = d.node.child_by_field_name("body")
        if body is not None:
            assignments(d.local, body)
    return out


def _decorators(file: PyFile) -> dict[str, list[tuple[str, str | None]]]:
    """The decorators on a function and any explicit registration class."""
    out: dict[str, list[tuple[str, str | None]]] = {}
    if not file.has(b"group", b"command"):
        return out
    for definition in pyast.iter_definitions(file.root, functions=True):
        if definition.kind != "function":
            continue
        for node in definition.decorators:
            name, call = pyast.decorator_call(node)
            if name:
                # An explicit class expression we cannot resolve does not prove that the command is a group.
                cls = (pyast.dotted(call.kwargs["cls"]) or "") if call is not None and "cls" in call.kwargs else None
                out.setdefault(definition.local, []).append((name, cls))
    return out


def _parameter_sites(file: PyFile) -> list[list[object]]:
    if not file.has(b"@"):
        return []
    found = []
    for definition in pyast.iter_definitions(file.root, functions=True):
        if definition.kind != "function" or len(definition.decorators) < 2:
            continue
        decorators = [(node, *pyast.decorator_call(node)) for node in definition.decorators]
        names = [name for _, name, _ in decorators if name]
        for node, name, call in decorators:
            if name and call is None:
                expression = ["name", name]
            elif name and call is not None and "type" in call.kwargs:
                expression = _expression(node.named_children[0])
            else:
                continue
            found.append([definition.local, names, expression, node.start_byte, node.start_point.row + 1])
    return found
