"""Where a TypeScript or JavaScript file still uses a name that another file no longer has.

A name is followed through the imports and re-exports that bring it, with ``require`` and ``module.exports`` too, until a file defines it.
Where an import that is not relative leads (an alias of the project's configuration, a package of the repository), the graph says. A
property of an object is not followed: such a use is unclear. So is a name that ``require`` brings and nothing gives any more: a module
can set what it exports in ways that no text shows.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Literal

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.languages.of_file import as_text_says, suffix
from pipeline.ts_file_walker import _TS_EXTENSIONS
from pipeline.ts_modules import relative_import
from pipeline.ts_parser import parse_file

Answer = Literal["broken", "unclear", "found"]
_NAMES = frozenset({"identifier", "type_identifier", "shorthand_property_identifier"})
#: Nodes whose field ``name`` declares a name in the scope around them.
_DECLARES = frozenset({
    "function_declaration", "generator_function_declaration", "class_declaration", "abstract_class_declaration",
    "interface_declaration", "type_alias_declaration", "enum_declaration", "variable_declarator", "function_signature",
    "internal_module", "function_expression", "class", "type_parameter",
})  # fmt: skip
#: Nodes that hold patterns: every plain name in one is declared.
_PATTERNS = frozenset({"object_pattern", "array_pattern", "required_parameter", "optional_parameter", "catch_clause", "rest_pattern"})


@dataclass
class _File:
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)  # local name -> (specifier, name there; "*": the module)
    exports: dict[str, tuple[str, str]] = field(default_factory=dict)  # exported name -> (specifier or "", name there)
    stars: list[str] = field(default_factory=list)  # the specifiers of ``export * from``, of ``module.exports = require(...)``
    given: set[str] = field(default_factory=set)  # exported where it is defined: ``export function f``, ``exports.f = ...``
    declared: set[str] = field(default_factory=set)  # every name a statement or a parameter declares, in any scope
    named: list[tuple[int, str, str]] = field(default_factory=list)  # (line, name, the import, export or specifier it is in)
    used: dict[str, list[tuple[int, str | None]]] = field(default_factory=lambda: defaultdict(list))  # name -> (line, object)
    says_all: bool = False  # it has an ``export`` or ``import`` statement: then those say all that others can take (ECMAScript modules)
    sets_more: bool = False  # ... but for ``module.exports``, ``exports.price`` and ``export = run``


@dataclass
class TsFiles:
    files: set[str]
    text: Callable[[str], str]
    leads: Callable[[str, str], str | None] = lambda _path, _specifier: None  # (file, specifier) -> the file, for one that is not relative
    extensions: frozenset[str] = _TS_EXTENSIONS
    _read: dict[str, _File] = field(default_factory=dict)

    def uses(self, path: str, gone: Node, home: str, had_it: frozenset[str] = frozenset()) -> Iterator[tuple[int, Answer]]:
        """The lines of the file at *path* that use *gone*, which the file *home* lost, or have what took its place. *had_it*: the files that
        passed the name on and do no more."""
        name, homes = gone.name, had_it | {home}
        if suffix(self._with_ending(path)) not in self.extensions:
            return
        file = self._file(path)
        member = gone.kind == NodeKind.METHOD
        if not member:
            for line, there, specifier in file.named:
                if there == name:
                    yield from self._answer(line, self._follow(path, specifier, name, homes))
        for local, (specifier, there) in file.imports.items():
            if there == name and not member:
                for line, on in file.used.get(local, []):
                    if on is None:
                        found = self._follow(path, specifier, name, homes)
                        yield from self._answer(line, "unclear" if found == "broken" and local in file.declared else found)
        for line, on in file.used.get(name, []):
            if on is not None:
                specifier, there = file.imports.get(on, ("", ""))
                if member or not specifier:
                    yield from self._answer(line, "unclear" if member else None)
                elif there == "*":
                    found = self._follow(path, specifier, name, homes)
                    yield from self._answer(line, "unclear" if found == "broken" and on in file.declared else found)
            elif name not in file.imports and not member and path == home and name not in file.declared:
                yield line, "unclear"  # the platform or a declaration file may give a global of that name

    def exported_no_more(self, path: str, old_path: str, before: str) -> Iterator[tuple[str, int]]:
        """The names that the file exported when it was *before*, at *old_path*, and does not now, each with its old line."""
        old = _read_file(old_path, before.encode())
        new = self._file(path) if path in self.files and path == old_path else _File()
        lines = {name: line for line, name, _ in reversed(old.named)}
        for name, (_, there) in old.exports.items():
            if name != "default" and name not in new.exports and name not in new.given:
                yield name, lines.get(there) or min((line for line, _ in old.used.get(there, ())), default=1)

    @staticmethod
    def _answer(line: int, found: Answer | None) -> Iterator[tuple[int, Answer]]:
        if found is not None:
            yield line, found

    def _follow(self, path: str, specifier: str, name: str, homes: frozenset[str], seen: frozenset[str] = frozenset()) -> Answer | None:
        """What *name* is in the module that *specifier* names in *path*: "found" where it leads to a definition or out of the
        repository, "broken" where it came from one of *homes* and nothing gives it any more, None where neither is known."""
        if specifier.startswith("."):
            target = relative_import(specifier, self._with_ending(path), self.files)
        elif (target := self.leads(path, specifier)) is None:
            return "found" if self._outside(specifier) else "unclear"
        if target is None:
            return "broken" if any(self._meant(path, specifier, home) for home in homes) else None
        if target in seen:
            return None
        file, seen = self._file(target), seen | {target}
        if name in file.exports:
            onward, there = file.exports[name]
            if not onward and there in file.imports:
                onward, there = file.imports[there]
            if onward:
                return "found" if there == "*" else self._follow(target, onward, there, homes, seen)
            return "found" if there in file.declared else None
        if name in file.given:
            return "found"
        found = [self._follow(target, star, name, homes, seen) for star in file.stars]
        if "found" in found:
            return "found"
        if target in homes:
            here = name in file.declared or any(on is None for _, on in file.used.get(name, ()))  # ``tax.rate`` is no name of this file
            here = here and (file.sets_more or not file.says_all)
            return "unclear" if here or "unclear" in found else "broken"
        return "broken" if "broken" in found else "unclear" if "unclear" in found else None

    def _outside(self, specifier: str) -> bool:
        """No folder or file of the repository has the last part of the name a non-relative import writes."""
        last = PurePosixPath(specifier).name
        return last not in self._parts

    @property
    def _parts(self) -> set[str]:
        if not hasattr(self, "_known"):
            self._known = {x for p in self.files for x in (*PurePosixPath(p).parts, PurePosixPath(p).stem)}
        return self._known

    def _meant(self, path: str, specifier: str, home: str) -> bool:
        """The import named *home*, a file that is gone."""
        return home not in self.files and relative_import(specifier, self._with_ending(path), {home}) == home

    def _with_ending(self, path: str) -> str:
        return path if suffix(path) else as_text_says(path, self.text(path))

    def _file(self, path: str) -> _File:
        if path not in self._read:
            self._read[path] = _read_file(path, self.text(path).encode())
        return self._read[path]


def _bound_in(pattern: Any) -> Iterator[Any]:
    """The names that ``{ price, tax: levy }`` binds."""
    for part in pattern.named_children if pattern is not None else ():
        inner = part.child_by_field_name("value") if part.type == "pair_pattern" else part
        yield from [inner] if inner.type in ("identifier", "shorthand_property_identifier_pattern") else _bound_in(inner)


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _read_file(path: str, source: bytes) -> _File:
    out = _File()
    todo: list[tuple[Any, bool]] = [(parse_file(path, source).tree.root_node, False)]
    while todo:
        node, pattern = todo.pop()
        kind = node.type
        specifier = _text(node.child_by_field_name("source")).strip("'\"`") if kind in ("import_statement", "export_statement") else ""
        if kind == "import_statement":
            out.says_all = True
            _read_import(node, specifier, out)
            continue
        if kind == "export_statement":
            out.says_all = True
            out.sets_more = out.sets_more or any(part.type == "=" for part in node.children)
            _read_export(node, specifier, out)
            if specifier:
                continue
        elif kind == "variable_declarator":
            _read_require(node, out)
        elif kind == "assignment_expression":
            _read_module_exports(node, out)
        name = node.child_by_field_name("name") if kind in _DECLARES else None
        if name is not None and name.type in _NAMES:
            out.declared.add(_text(name))
        elif kind == "member_expression":
            on = node.child_by_field_name("object")
            read = node.child_by_field_name("property")
            if required := _required(on):  # ``require('./run').price``: the module has no name here
                out.imports[_text(on)] = (required, "*")
                out.declared.add(_text(on))
            out.used[_text(read)].append((read.start_point[0] + 1, _text(on) if required or on.type == "identifier" else ""))
            todo.append((on, False))
            continue
        elif kind == "nested_type_identifier":
            read = node.child_by_field_name("name")
            out.used[_text(read)].append((read.start_point[0] + 1, _text(node.child_by_field_name("module"))))
            continue
        elif kind == "shorthand_property_identifier_pattern" or (pattern and kind == "identifier"):
            out.declared.add(_text(node))
        elif kind in _NAMES:
            out.used[_text(node)].append((node.start_point[0] + 1, None))
        for i, child in enumerate(node.children):
            if (child == name and child.type in _NAMES) or (kind == "export_statement" and child.type == "export_clause"):
                continue
            part = node.field_name_for_child(i)
            holds = kind in _PATTERNS or (pattern and kind in ("pair_pattern", "assignment_pattern"))
            holds = holds or (kind == "variable_declarator" and part == "name") or (kind == "arrow_function" and part == "parameter")
            todo.append(
                (child, (holds and part not in ("value", "right", "type", "body", "key")) or (kind == "pair_pattern" and part == "value"))
            )
    return out


def _read_import(node: Any, specifier: str, out: _File) -> None:
    clause = next((c for c in node.children if c.type == "import_clause"), None)
    for part in clause.children if clause is not None else ():
        if part.type == "identifier":
            out.imports[_text(part)] = (specifier, "default")
        elif part.type == "namespace_import":
            out.imports[_text(part.named_children[-1])] = (specifier, "*")
        elif part.type == "named_imports":
            for spec in (s for s in part.children if s.type == "import_specifier"):
                name = _text(spec.child_by_field_name("name"))
                out.imports[_text(spec.child_by_field_name("alias")) or name] = (specifier, name)
                out.named.append((spec.start_point[0] + 1, name, specifier))


def _required(node: Any) -> str:
    """The specifier of ``require('./run')``; "" for anything else."""
    if node is None or node.type != "call_expression" or _text(node.child_by_field_name("function")) != "require":
        return ""
    given = node.child_by_field_name("arguments").named_children
    return _text(given[0]).strip("'\"`") if len(given) == 1 and given[0].type == "string" else ""


def _read_require(node: Any, out: _File) -> None:
    """``const run = require('./run')``, ``const { price, tax: levy } = require('./run')``."""
    name, specifier = node.child_by_field_name("name"), _required(node.child_by_field_name("value"))
    if not specifier:
        return
    if name.type == "identifier":
        out.imports[_text(name)] = (specifier, "*")
    for part in name.named_children if name.type == "object_pattern" else ():
        local = part.child_by_field_name("value") if part.type == "pair_pattern" else part
        there = _text(part.child_by_field_name("key")) if part.type == "pair_pattern" else _text(part)
        if local.type in ("identifier", "shorthand_property_identifier_pattern"):
            out.imports[_text(local)] = (specifier, there)
            out.used[_text(local)].append((part.start_point[0] + 1, None))


def _read_module_exports(node: Any, out: _File) -> None:
    """``module.exports = { price, tax: levy }``, ``module.exports = require('./run')``, ``exports.price = ...``."""
    written, right = _text(node.child_by_field_name("left")), node.child_by_field_name("right")
    if written != "module.exports":
        on, _, name = written.rpartition(".")
        if on in ("module.exports", "exports"):
            out.sets_more = True
            _give(name, right, out)
        return
    out.sets_more = True
    if specifier := _required(right):
        out.stars.append(specifier)
    for part in right.named_children if right.type == "object" else ():
        if part.type == "shorthand_property_identifier":
            out.exports[_text(part)] = ("", _text(part))
        elif part.type == "pair":
            _give(_text(part.child_by_field_name("key")), part.child_by_field_name("value"), out)
        elif part.type == "method_definition":
            out.given.add(_text(part.child_by_field_name("name")))
        elif part.type == "spread_element" and (specifier := _required(part.named_children[0])):
            out.stars.append(specifier)


def _give(name: str, value: Any, out: _File) -> None:
    if value.type == "identifier":
        out.exports[name] = ("", _text(value))
    elif value.type == "member_expression" and (specifier := _required(value.child_by_field_name("object"))):
        out.exports[name] = (specifier, _text(value.child_by_field_name("property")))
    else:
        out.given.add(name)


def _read_export(node: Any, specifier: str, out: _File) -> None:
    """``export { price } from './run'``, ``export * from``, ``export function price``, ``export default``."""
    if any(part.type == "default" for part in node.children):
        out.given.add("default")
    declared = node.child_by_field_name("declaration")
    for part in (
        (declared, *(declared.named_children if declared.type in ("lexical_declaration", "variable_declaration") else ()))
        if declared
        else ()
    ):
        name = part.child_by_field_name("name")
        out.given.update(_text(n) for n in ([name] if name is not None and name.type in _NAMES else _bound_in(name)))
    for part in node.children:
        if part.type == "*":
            out.stars.append(specifier)
        elif part.type == "export_clause":
            for spec in (s for s in part.children if s.type == "export_specifier"):
                name = _text(spec.child_by_field_name("name"))
                out.exports[_text(spec.child_by_field_name("alias")) or name] = (specifier, name)
                if specifier:
                    out.named.append((spec.start_point[0] + 1, name, specifier))
                else:
                    out.used[name].append((spec.start_point[0] + 1, None))
