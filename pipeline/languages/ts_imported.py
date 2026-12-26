"""What a file of TypeScript or JavaScript takes from another one by name: a link to the class, function, type or constant itself.

``import { Cart } from "./index"`` names a file that may only pass ``Cart`` on, ``export * from "./cart"``. The file with ``Cart`` is found as for a call
of it (``TsCallTracer.resolve_export``: ECMAScript's ResolveExport), so an import and a call of one name lead to one symbol. The link to the
file that the import names stands beside it (``ts_import_resolver``): that file is loaded, too.

An import takes more than a call runs: of ``export default connect(state)(translated()(Nav))`` it takes ``Nav``, for whoever changes ``Nav`` changes
what the importer has. That is said here, and not to who follows calls and bases: what ``connect`` makes of ``Nav`` is no ``Nav``.
"""

from __future__ import annotations

from collections.abc import Collection, Iterator
from typing import TYPE_CHECKING, Any

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Edge
from pipeline.ts_files import frontend_files
from pipeline.ts_import_resolver import NAMED, name_asked_for, said_of
from pipeline.ts_modules import GUESSED
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_scopes import FUNCTIONS, member_key
from pipeline.ts_shown import DEFAULT

if TYPE_CHECKING:
    from pipeline.languages.ts_calls import Module, TsCallTracer

_TYPES_ALONE = frozenset({NodeKind.INTERFACE, NodeKind.TYPE_ALIAS})  # no value has the name by them
_TYPES = _TYPES_ALONE | {NodeKind.CLASS, NodeKind.ENUM}
_TEXTS = frozenset({"false", "null", "number", "regex", "string", "template_string", "true"})


def link_imported(tracer: TsCallTracer, files: Collection[str] | None) -> None:
    """Link what these files, or all, import by name. What one of them takes as a value is not dead (``dead_code_refs``)."""
    for node in frontend_files(tracer.graph, None if files is None else set(files)):
        used: set[str] = set()
        for item in (node.metadata or {}).get("imports", ()):
            if (said := said_of(item)) is None:
                continue
            path, confidence, metadata = said
            for spec in item.get("specifiers", ()):
                is_type = spec.get("type_only", False) or item.get("type_only", False)
                is_whole = item.get("loaded_by") == "require" and "at" not in spec  # ``import Any = require("./shop")``
                symbols = _given_by(tracer, path, name_asked_for(spec), spec["name"], is_type=is_type, is_whole=is_whole)
                place = (
                    {"call_at": spec["at"]} if "at" in spec else {}
                )  # first: what each says beyond the others comes behind it in a stored link
                kind = EdgeType.USES_TYPE if is_type else EdgeType.IMPORTS
                for symbol in symbols:
                    sure = min(confidence, GUESSED) if tracer.is_guess(node.id, symbol) else confidence
                    tracer.graph.add_edge(Edge(node.id, symbol, kind, sure, {"import_style": NAMED, **place, **metadata}))
                if not is_type:
                    used.update(symbols)
        if used:
            node.metadata = {**(node.metadata or {}), "dead_code_refs": sorted(used.union((node.metadata or {}).get("dead_code_refs", ())))}


def _given_by(tracer: TsCallTracer, path: str, name: str, called: str, *, is_type: bool, is_whole: bool) -> list[str]:
    """The symbols that a file exports under a name, wherever they stand: one name can be a type and a value, ``type Order`` beside ``const Order``.
    A type alone is all that ``import type`` takes of such a pair. A constant that is no symbol gives what it holds: of ``interface Known`` beside
    ``const Known = Cart as ...`` an import of the value takes ``Cart``, too. *called*: the name that the importer gives it."""
    module = tracer.module(path)
    if module is None:
        return []
    if module.is_whole and (is_whole or _is_name(module.made, called)):  # ``const Shop = require("./shop")`` with ``export = Shop``
        name = DEFAULT
    found = _named_in(module, module.made, called) if name == DEFAULT and not module.component else None
    found = found or _taken_from(tracer, module, name)
    if found is None and name == DEFAULT and not module.has_esm:
        found = _all_of_commonjs(tracer, module, called)
    symbols: list[str] = []
    seen: set[tuple[str, str]] = set()
    while found is not None and found[0] == "local" and (found[1].path, found[2]) not in seen:
        _, at, own = found
        seen.add((at.path, own))
        here = _exported(tracer, at.symbols.get(own) or [symbol for symbol in [at.decls.get(own)] if symbol is not None])
        types = [symbol for symbol in here if symbol.rpartition(":")[2] in _TYPES]
        symbols += types if is_type and types else here
        if (is_type and here) or any(symbol.rpartition(":")[2] not in _TYPES_ALONE for symbol in here) or own in at.assigned:
            break
        value = _held(at, own)
        found = (_named_in(at, value, called) or _made_from(tracer, at, value)) if value is not None else None
    return symbols


def _held(at: Module, name: str) -> Any:
    """The value that a variable of a module is given where it is declared."""
    return unwrap_expression(at.variables.get(name, (None, None))[1])


def _is_name(value: Any, name: str) -> bool:
    return value is not None and value.type == "identifier" and value.text == name.encode()


def _named_in(module: Module, value: Any, called: str) -> tuple | None:
    """Of all that makes a value the symbol that the importer names: ``Logger`` of ``Logger.getInstance()``."""
    is_named = value is not None and called in module.decls and called.encode() in _outside_of_functions(value)
    return ("local", module, called) if is_named else None


def _exported(tracer: TsCallTracer, symbols: list[str]) -> list[str]:
    """Those of one name that are exported: with ``export type Level`` a ``const Level`` can stand for the file alone. All, where none says so."""
    said = [symbol for symbol in symbols if (node := tracer.graph.get_node(symbol)) is not None and (node.metadata or {}).get("exported")]
    return said or symbols


def _taken_from(tracer: TsCallTracer, module: Module, name: str) -> tuple | None:
    """Where an import of a name leads. A default that is made of itself, through whatever files, is not known."""
    says = lambda at, wanted: _says(tracer, at, wanted, is_asked=at is module)  # noqa: E731
    return tracer.worked_out((module.path, name, "import"), lambda: tracer.follow_export(module, name, says))


def _says(tracer: TsCallTracer, at: Module, wanted: str, *, is_asked: bool) -> tuple | None:
    """What a module gives to who imports a name, where that is more than a call is told, or less: see ``TsCallTracer.follow_export``. *is_asked*:
    whether the import names this very module, and no index that passes it on."""
    if wanted == DEFAULT and at.made is not None and not at.component:  # a component file is itself what an import of it gives
        if at.made.type == "identifier":  # ``export = Shop``
            return _step_to(tracer, at, at.made) or ()
        return _made_from(tracer, at, at.made) or ()
    whole = _held(at, at.made.text.decode()) if at.made is not None and at.made.type == "identifier" else at.made
    if at.is_whole and whole is not None and whole.type == "object":  # ``export = { run }``
        held = {_key(part): part.child_by_field_name("value") or part for part in whole.named_children if part.type != "comment"}
        return (_step_to(tracer, at, unwrap_expression(held[wanted])) if wanted in held else None) or ()
    if (
        not is_asked and not at.has_esm and wanted in at.decls
    ):  # ``export *`` passes on what a CommonJS module gives, and not all that it has
        names = tracer.worked_out((at.path, "names given"), lambda: _names_given(at))
        return () if names is not None and wanted not in names else None
    return None


def _made_from(tracer: TsCallTracer, at: Module, value: Any) -> tuple | None:
    """The first thing of the project that a value is made of, and that is no text."""
    for node in _made_of(value):
        step = _step_to(tracer, at, node)
        step = _taken_from(tracer, step[1], step[2]) if step is not None and step[0] == "from" else step
        if step is not None and step[0] == "local" and _leads_on(*step[1:]):
            return step
    return None


def _made_of(value: Any) -> Iterator[Any]:
    """The names that a value is made of, the likeliest first: ``Nav`` of ``connect(state)(translated()(Nav))``, ``Shop`` of ``new Shop(1)``, ``run`` of
    ``run.bind(null)``. What a call is given can be a text, ``register("home", page)``: then it is the next one."""
    todo = [value]
    while todo:
        node = unwrap_expression(todo.pop())
        if node is None:
            continue
        if node.type in ("identifier", "member_expression"):
            yield node
        elif node.type == "class" and (name := node.child_by_field_name("name")) is not None:
            yield name
        elif node.type in ("await_expression", "binary_expression"):  # ``Local ?? Shared``
            todo += reversed(node.named_children)
        elif node.type == "ternary_expression":
            todo += [node.child_by_field_name("alternative"), node.child_by_field_name("consequence")]
        elif node.type == "new_expression":
            todo.append(node.child_by_field_name("constructor"))
        elif node.type == "call_expression":
            function, args = node.child_by_field_name("function"), node.child_by_field_name("arguments")
            is_bound = function.type == "member_expression" and function.child_by_field_name("property").text == b"bind"
            if is_bound:
                todo.append(function.child_by_field_name("object"))
            elif args is None or args.type == "template_string":  # ``styled(Button)`...` ``
                todo += [function] if function.type == "call_expression" else []
            else:
                todo += [arg for arg in reversed(args.named_children) if arg.type != "comment"]


def _step_to(tracer: TsCallTracer, at: Module, node: Any) -> tuple | None:
    """Where a name of a module leads, as ``_exported_by`` says it."""
    if node is None or node.type not in ("identifier", "shorthand_property_identifier", "type_identifier"):
        return tracer.bind_reference(at, node)
    return tracer.bound_by(at, node.text.decode())


def _leads_on(at: Module, name: str) -> bool:
    """Whether a name of a module is a symbol, or a constant that can be made of one; none that holds a text or a number."""
    value = _held(at, name)
    return (
        value.type not in _TEXTS and (name in at.decls or value.type not in ("array", "object")) if value is not None else name in at.decls
    )


def _all_of_commonjs(tracer: TsCallTracer, module: Module, called: str) -> tuple | None:
    """What an import of the default of a CommonJS module takes: ``Shop`` of ``module.exports = Shop``. Not every way to say that is read here,
    ``exports.default = Shop`` or one inside of an ``if``: there it is what has the importer's name for it."""
    if (found := tracer.given_whole(module)) is not None:
        return found
    if (found := _made_from(tracer, module, tracer.value_given_whole(module))) is not None:
        return found
    return ("local", module, called) if called in module.decls else None


def _names_given(module: Module) -> set[str] | None:
    """The names that a CommonJS module gives by what stands in it outside of functions: ``module.exports = { open }``, ``exports.shut = shut``. None
    where that can be others, too."""
    names: set[str] = set()
    for child in module.tree.root_node.named_children:
        expr = child.named_child(0) if child.type == "expression_statement" else None
        is_whole = is_read = False
        while expr is not None and expr.type == "assignment_expression":
            holder, _, name = expr.child_by_field_name("left").text.decode().removeprefix("module.").partition(".")
            if holder == "exports" and "." not in name and "[" not in name:
                is_read, is_whole = True, is_whole or not name
                names |= {name} if name else set()
            expr = expr.child_by_field_name("right")
        if is_whole:
            keys = (
                {_key(part) for part in expr.named_children if part.type != "comment"}
                if expr is not None and expr.type == "object"
                else {""}
            )
            if any(not key or key.startswith("[") for key in keys):
                return None
            names |= keys
        elif not is_read and b"exports" in _outside_of_functions(child):
            return None
    return names


def _outside_of_functions(node: Any) -> set[bytes]:
    """The words of some code without those of the functions and classes in it, which who imports the file does not see."""
    found, todo = set[bytes](), [node]
    while todo:
        part = todo.pop()
        if part.type in FUNCTIONS or part.type in ("class", "class_declaration", "comment", "method_definition", "string"):
            continue
        found |= {part.text} if part.child_count == 0 else set()
        todo += part.children
    return found


def _key(part: Any) -> str:
    """The name of a part of ``{ open, shut: close, ring() {} }``; none for ``...more``."""
    if part.type == "shorthand_property_identifier":
        return part.text.decode()
    return (
        member_key(part.child_by_field_name("key" if part.type == "pair" else "name")) if part.type in ("pair", "method_definition") else ""
    )
