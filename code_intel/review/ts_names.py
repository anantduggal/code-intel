"""Where a TypeScript or JavaScript file still uses a name that another file no longer has.

A name is followed through the relative imports and re-exports that bring it. An alias of the project's configuration, a
property of an object and a CommonJS export are not followed: such a use is unclear.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Literal

from tree_sitter import Parser

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.ts_import_resolver import _resolve_relative
from pipeline.ts_parser import _TS_EXTENSIONS, _TS_GRAMMAR_EXTENSIONS, TS_LANGUAGE, TSX_LANGUAGE

Answer = Literal["broken", "unclear"]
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
    stars: list[str] = field(default_factory=list)  # the specifiers of ``export * from``
    declared: set[str] = field(default_factory=set)  # every name a statement or a parameter declares, in any scope
    named: list[tuple[int, str, str]] = field(default_factory=list)  # (line, name, the import, export or specifier it is in)
    used: dict[str, list[tuple[int, str | None]]] = field(default_factory=lambda: defaultdict(list))  # name -> (line, object)


@dataclass
class TsFiles:
    files: set[str]
    text: Callable[[str], str]
    extensions: frozenset[str] = _TS_EXTENSIONS
    _read: dict[str, _File] = field(default_factory=dict)

    def get_node(self, node_id: str) -> str | None:
        """For the import resolver, which looks a file up by its node."""
        path = node_id.rsplit(":", 2)[0]
        return path if path in self.files else None

    def uses(self, path: str, gone: Node, home: str) -> Iterator[tuple[int, Answer]]:
        """The lines of the file at *path* that use *gone*, which the file *home* lost."""
        name = gone.name
        if PurePosixPath(path).suffix not in self.extensions:
            return
        file = self._file(path)
        member = gone.kind == NodeKind.METHOD
        if not member:
            for line, there, specifier in file.named:
                if there == name:
                    yield from self._answer(line, self._lost(path, specifier, name, home))
        for local, (specifier, there) in file.imports.items():
            if there == name and not member:
                for line, on in file.used.get(local, []):
                    if on is None:
                        found = self._lost(path, specifier, name, home)
                        yield from self._answer(line, "unclear" if found and local in file.declared else found)
        for line, on in file.used.get(name, []):
            if on is not None:
                specifier, there = file.imports.get(on, ("", ""))
                if member or not specifier:
                    yield from self._answer(line, "unclear" if member else None)
                elif there == "*":
                    found = self._lost(path, specifier, name, home)
                    yield from self._answer(line, "unclear" if found and on in file.declared else found)
            elif name not in file.imports and not member and path == home and name not in file.declared:
                yield line, "unclear"  # the platform or a declaration file may give a global of that name

    @staticmethod
    def _answer(line: int, found: Answer | None) -> Iterator[tuple[int, Answer]]:
        if found is not None:
            yield line, found

    def _lost(self, path: str, specifier: str, name: str, home: str, seen: frozenset[str] = frozenset()) -> Answer | None:
        """The module that *specifier* names in *path* had *name* from *home* and no longer has it."""
        if not specifier.startswith("."):
            return None if self._outside(specifier) else "unclear"
        target = _resolve_relative(specifier, path, self)  # type: ignore[arg-type]
        if target is None:
            return "broken" if self._meant(path, specifier, home) else None
        if target in seen:
            return None
        file = self._file(target)
        if name in file.exports:
            onward, there = file.exports[name]
            if onward:
                return self._lost(target, onward, there, home, seen | {target})
            if there in file.declared:
                return None
            onward, there = file.imports.get(there, ("", ""))
            return self._lost(target, onward, there, home, seen | {target}) if onward and there != "*" else None
        found = [self._lost(target, s, name, home, seen | {target}) for s in file.stars]
        if target == home:
            return "unclear" if name in file.declared or name in file.used or "unclear" in found else "broken"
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
        return home not in self.files and _resolve_relative(specifier, path, _Only(home)) == home  # type: ignore[arg-type]

    def _file(self, path: str) -> _File:
        if path not in self._read:
            self._read[path] = _read_file(path, self.text(path).encode())
        return self._read[path]


@dataclass(frozen=True)
class _Only:
    path: str

    def get_node(self, node_id: str) -> str | None:
        return self.path if node_id.rsplit(":", 2)[0] == self.path else None


def _text(node: Any) -> str:
    return node.text.decode("utf-8", "replace") if node is not None else ""


def _read_file(path: str, source: bytes) -> _File:
    grammar = TS_LANGUAGE if PurePosixPath(path).suffix in _TS_GRAMMAR_EXTENSIONS else TSX_LANGUAGE
    out = _File()
    todo: list[tuple[Any, bool]] = [(Parser(grammar).parse(source).root_node, False)]
    while todo:
        node, pattern = todo.pop()
        kind = node.type
        specifier = _text(node.child_by_field_name("source")).strip("'\"`") if kind in ("import_statement", "export_statement") else ""
        if kind == "import_statement":
            _read_import(node, specifier, out)
            continue
        if kind == "export_statement":
            _read_export(node, specifier, out)
            if specifier:
                continue
        name = node.child_by_field_name("name") if kind in _DECLARES else None
        if name is not None and name.type in _NAMES:
            out.declared.add(_text(name))
        elif kind == "member_expression":
            on = node.child_by_field_name("object")
            read = node.child_by_field_name("property")
            out.used[_text(read)].append((read.start_point[0] + 1, _text(on) if on.type == "identifier" else ""))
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


def _read_export(node: Any, specifier: str, out: _File) -> None:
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
