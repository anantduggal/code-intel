"""The standard library's exported types with their methods, and what asks for an interface, as Go source without bodies.

Generics hand the caller's own types back: `sync.OnceValue(open)().Close()` calls a method of the module. An interface says
which methods of a module's type a place depends on: `var r io.Reader = file`, or `http.Client{Transport: retry}`, where a
struct's field asks for the interface, or `http.Handle("/", home)`, where a parameter does. And a type of the module that
embeds one of the library has its methods: `struct{ *net.TCPConn }` is a `net.Conn`.
`go_std.json` holds every exported type with all of its exported methods, and each type without export that one embeds
with its own; the fields of a struct that ask for such an interface or for `error`; every exported generic function and every
function with a parameter of such an interface; and the functions and variables that give one of the types which ask.
The other exported fields of these structs are there by name alone.
Every package is listed, so a type that is not here is not of the standard library. All of it is taken from the source of
the Go release it names, and nothing of it enters the graph. To write it again:

    python -m pipeline.languages.go_std "$(go env GOROOT)"
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable, Mapping
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from pipeline.languages.engine import Grammar, LanguageSpec, text
from pipeline.languages.go_build import build_condition, build_rank, head_of
from pipeline.languages.go_parse import parse_go, part

if TYPE_CHECKING:
    from tree_sitter import Node

_DECLARED = re.compile(r"(?:type|var|func(?: \(.*?\))?) \w+")  # what a declaration gives a name to
FACTS = Path(__file__).with_name("go_std.json")


@cache
def _facts() -> dict:
    return json.loads(FACTS.read_text())


def std_declarations() -> dict[str, dict[str, str]]:
    """Import path -> its declarations, after the imports they need, by their build_condition: `""` for those of every build."""
    return _facts()["packages"]


def std_name(path: str) -> str | None:
    """The name in the package clause of a package of the standard library; None for any other package."""
    return _facts()["names"].get(path) or (path.rsplit("/", 1)[-1] if path in std_declarations() else None)


def std_fields() -> dict[str, dict[str, str]]:
    """Import path -> type -> the exported fields that its declaration there leaves out."""
    return _facts()["fields"]


def read_release(goroot: Path) -> dict:
    """The release's name, and the declarations of each package another module can import."""
    grammar = Grammar(LanguageSpec(id="go", extensions=frozenset({".go"}), grammar_module="tree_sitter_go", queries=()))
    files: list[_File] = []
    places: set[str] = set()
    names: dict[str, str] = {}
    for path in sorted((goroot / "src").rglob("*.go")):
        where = path.relative_to(goroot / "src").parent
        closed = {"cmd", "internal", "vendor", "testdata", "builtin"} & set(where.parts)  # no module can import these
        if not (closed or path.name.endswith("_test.go") or any(part.startswith(("_", ".")) for part in path.parts)):
            source = path.read_bytes()
            head, name, _cgo = head_of(source.decode())
            condition = build_condition(path.name, head)
            places.add(where.as_posix())
            if build_rank(condition):  # not what only `-tags` compiles, such as a script
                names[where.as_posix()] = name
                files.append(_File(where.as_posix(), parse_go(grammar, source).root_node, source, condition))
    aliases = [alias for file in files for alias in file.aliases()]
    interfaces = _with_aliases({_ERROR, *(name for file in files for name in file.interfaces())}, aliases)
    askers = _with_aliases({name for file in files for name in file.askers(interfaces)}, aliases)
    declared = {(file.where, name): (file, node) for file in files for name, node in file.values.items()}
    variables: dict[_File, list[str]] = {}
    for (_where, name), (file, node) in declared.items():
        found = _variable_type(file, node, declared) if name[:1].isupper() and node.type == "var_spec" else None
        if found is not None and found[0].names([found[1]]) & (interfaces | askers):
            variables.setdefault(found[0], []).append(f"var {name} {found[2]}{found[0].line(found[1].start_byte, found[1].end_byte)}")
    made = _Made(files)
    packages: dict[str, dict[str, set[str]]] = {place: {} for place in places}  # import path -> declaration -> its conditions
    for file in files:
        for line in (*file.declarations(interfaces, askers, made), *variables.get(file, ())):
            packages[file.where].setdefault(line, set()).add(file.condition)
    imports: dict[str, set[str]] = {}
    for file in files:
        imports.setdefault(file.where, set()).update(file.used)
    return {
        "release": (goroot / "VERSION").read_text().split()[0],
        "names": {path: name for path, name in sorted(names.items()) if name != path.rsplit("/", 1)[-1]},  # not the last part of the path
        "packages": {
            path: {
                condition: "\n".join([*sorted(imports.get(path, ())), *sorted(lines)])
                for condition, lines in sorted(_by_build(found).items())
            }
            for path, found in sorted(packages.items())
        },
        "fields": _other_fields(files, packages, grammar),
    }


def _other_fields(files: list[_File], packages: Mapping[str, Iterable[str]], grammar: Grammar) -> dict[str, dict[str, str]]:
    """The exported fields of the structs that are listed, but for those that stand in their declaration."""
    listed: dict[_Name, set[str]] = {}
    for where, lines in packages.items():
        source = "\n".join(["package p", *(line for line in lines if line.startswith("type ")), ""]).encode()
        shown = _File(where, grammar.parse(source).root_node, source, "")
        for name, spec in shown.specs.items():
            listed[where, name] = shown.field_names(spec)
    out: dict[str, dict[str, set[str]]] = {}
    for file in files:
        for name, spec in file.specs.items():
            if left := file.field_names(spec) - listed.get((file.where, name), file.field_names(spec)):
                out.setdefault(file.where, {}).setdefault(name, set()).update(left)
    return {path: {name: " ".join(sorted(fields)) for name, fields in sorted(types.items())} for path, types in sorted(out.items())}


def _by_build(found: dict[str, set[str]]) -> dict[str, list[str]]:
    """The declarations of a package by their build_condition, which counts only where a name has several."""
    said: dict[str, list[str]] = {}
    for line in found:
        said.setdefault(line[: m.end()] if (m := _DECLARED.match(line)) is not None else line, []).append(line)
    out: dict[str, list[str]] = {"": []}
    for lines in said.values():
        for line in lines:
            each = found[line] if len(lines) > 1 else {""}
            out.setdefault("" if "" in each else " || ".join(sorted(each)), []).append(line)
    return out


_Name = tuple[str, str]  # import path, type
_ERROR: _Name = ("", "error")


def _with_aliases(types: set[_Name], aliases: list[tuple[_Name, set[_Name]]]) -> set[_Name]:
    """The types, and the aliases of them, and of those."""
    while more := {alias for alias, named in aliases if named & types} - types:
        types = types | more
    return types


def _variable_type(file: _File, node: Node | None, declared: dict[_Name, tuple[_File, Node]]) -> tuple[_File, Node, str] | None:
    """The type a package variable is written with, or has from a simple value: where its node is, and a `*` before it."""
    pointer, seen = "", set()
    while node is not None and node.id not in seen:
        seen.add(node.id)
        if node.type in ("var_spec", "function_declaration"):
            written = node.child_by_field_name("type" if node.type == "var_spec" else "result")
            if written is not None:
                return (file, written, pointer) if written.type != "parameter_list" else None
            values = node.child_by_field_name("value")
            node = values.named_children[0] if values is not None and len(values.named_children) == 1 else None
        elif node.type == "unary_expression" and node.children[0].type == "&":
            pointer, node = "*", node.child_by_field_name("operand")
        elif node.type == "composite_literal":
            return file, part(node, "type"), pointer
        elif node.type in ("identifier", "call_expression"):
            named = node.child_by_field_name("function") if node.type == "call_expression" else node
            file, node = declared.get((file.where, text(named, file.source)), (file, None))
        else:
            return None
    return None


class _File:
    """One source file: the exported declarations worth keeping, each on one line, without a body."""

    def __init__(self, where: str, root: Node, source: bytes, condition: str) -> None:
        self.where, self.source, self.condition = where, source, condition
        self.imports: dict[str, tuple[str, str]] = {}  # name -> path and line
        self.used: set[str] = set()  # the import lines that what was taken from this file needs
        self.types: dict[str, Node] = {}  # exported name -> type_spec or type_alias
        self.specs: dict[str, Node] = {}  # the same, exported or not
        self.methods: dict[str, list[Node]] = {}  # type, exported or not -> its method declarations
        self.values: dict[str, Node] = {}  # variable or function, exported or not -> var_spec or function_declaration
        self.functions: list[Node] = []
        for node in root.named_children:
            if node.type == "import_declaration":
                self._read_imports(node)
            elif node.type == "type_declaration":
                specs = [s for s in node.named_children if s.type in ("type_spec", "type_alias")]
                self.specs |= {self._name(s): s for s in specs}
                self.types |= {name: s for name, s in self.specs.items() if name[:1].isupper()}
            elif node.type == "var_declaration":
                specs = [s for c in node.named_children for s in (c.named_children if c.type == "var_spec_list" else [c])]
                self.values |= {self._name(s): s for s in specs if s.type == "var_spec"}
            elif node.type == "function_declaration":
                self.values[self._name(node)] = node
            elif node.type == "method_declaration":
                self.methods.setdefault(self._receiver(node), []).append(node)
            if node.type in ("function_declaration", "method_declaration") and self._name(node)[:1].isupper():
                if node.type == "function_declaration" or self._receiver(node)[:1].isupper():
                    self.functions.append(node)

    def interfaces(self) -> list[_Name]:
        """The interfaces that have methods."""
        made = ((name, part(spec, "type")) for name, spec in self.types.items())
        return [(self.where, name) for name, t in made if t.type == "interface_type" and any(m.type != "comment" for m in t.named_children)]

    def askers(self, interfaces: set[_Name]) -> list[_Name]:
        """The types that ask for an interface: with a field, or a parameter of their own or of a method."""
        types = [name for name, spec in self.types.items() if self.names(self._parts(spec)) & interfaces - {(self.where, name)}]
        methods = (
            f for f in self.functions if f.type == "method_declaration" and self.names([f.child_by_field_name("parameters")]) & interfaces
        )
        return [(self.where, name) for name in (*types, *map(self._receiver, methods))]

    def aliases(self) -> list[tuple[_Name, set[_Name]]]:
        """Each alias, and what it is declared as."""
        made = [(name, part(spec, "type")) for name, spec in self.types.items() if spec.type == "type_alias"]
        return [((self.where, name), self.names([t])) for name, t in made if t.type in ("type_identifier", "qualified_type")]

    def declarations(self, interfaces: set[_Name], askers: set[_Name], made: _Made) -> list[str]:
        out = []
        for name, spec in self.types.items():
            asks = bool(self.names(self._parts(spec)) & interfaces) or spec.child_by_field_name("type_parameters") is not None
            out += made.declarations(self, name, spec, asks)
        for f in self.functions:
            if f.type == "method_declaration":  # come with their type
                continue
            generic = f.child_by_field_name("type_parameters") is not None
            result = [r for r in [f.child_by_field_name("result")] if r is not None]
            if generic or self.names([f.child_by_field_name("parameters")]) & interfaces or self.names(result) & askers:
                out.append(self.head(f, f))
        return out

    def head(self, start: Node, f: Node) -> str:
        """The text from a node to the body of the function it is in."""
        body = f.child_by_field_name("body")
        return self.line(start.start_byte, body.start_byte if body is not None else f.end_byte)

    def _parts(self, spec) -> list:
        """What a type's declaration shows of it: the exported fields of a struct, all of any other type."""
        made_of = spec.child_by_field_name("type")
        return self._fields(spec) if made_of.type == "struct_type" else [made_of]

    def _name(self, node) -> str:
        return text(node.child_by_field_name("name"), self.source)

    def _receiver(self, method) -> str:
        return text(method.child_by_field_name("receiver"), self.source).split("[")[0].split()[-1].strip("(*)")

    def line(self, start: int, end: int) -> str:
        line = " ".join(self.source[start:end].decode().split())
        used = set(re.findall(r"\b(\w+)\.", line))
        self.used |= {told for name, (_path, told) in self.imports.items() if name in used}
        return line

    def names(self, type_nodes: list) -> set[_Name]:
        """The types that type expressions name."""
        out: set[_Name] = set()
        stack = list(type_nodes)
        while stack:
            n = stack.pop()
            if n.type == "qualified_type":
                out.add((self.imports.get(text(n.child_by_field_name("package"), self.source), ("",))[0], self._name(n)))
            elif n.type == "type_identifier":
                name = text(n, self.source)
                out.add(_ERROR if name == "error" else (self.where, name))
            else:
                stack.extend(n.named_children)
        return out

    def _fields(self, spec) -> list:
        """The exported fields of a struct."""
        return [f for f in self._all_fields(spec) if self._field_name(f)[:1].isupper()]

    def _all_fields(self, spec) -> list:
        made_of = spec.child_by_field_name("type")
        bodies = made_of.named_children if made_of.type == "struct_type" else []
        return [f for body in bodies for f in body.named_children if f.type == "field_declaration"]

    def field_names(self, spec) -> set[str]:
        """The names of the exported fields of a struct, without those of embedded types."""
        names = {text(name, self.source) for f in self._all_fields(spec) for name in f.children_by_field_name("name")}
        return {name for name in names if name[:1].isupper()}

    def embedded(self, spec) -> list:
        """The fields of a struct that embed a type, and the types that an interface embeds."""
        fields = [f for f in self._all_fields(spec) if f.child_by_field_name("name") is None]
        made_of = spec.child_by_field_name("type")
        return fields or [m for m in made_of.named_children if made_of.type == "interface_type" and m.type == "type_elem"]

    def _field_name(self, f) -> str:
        name = f.child_by_field_name("name")
        return text(name, self.source) if name is not None else self.embedded_name(f)

    def embedded_name(self, f) -> str:
        return text(f.child_by_field_name("type") or f, self.source).split("[")[0].rpartition(".")[2].strip("*() ")

    def type_line(self, spec, fields: list) -> str:
        """A type's declaration, of a struct with these fields only."""
        made_of = spec.child_by_field_name("type")
        if made_of.type not in ("struct_type", "interface_type"):
            return self.line(spec.start_byte, spec.end_byte)
        kept = fields if made_of.type == "struct_type" else [m for m in made_of.named_children if m.type != "comment"]
        inside = "; ".join(m if isinstance(m, str) else self.line(m.start_byte, m.end_byte) for m in kept)
        return f"{self.line(spec.start_byte, made_of.start_byte)} {made_of.type.removesuffix('_type')}{{{inside}}}"

    def _read_imports(self, node) -> None:
        for spec in [s for c in node.named_children for s in (c.named_children if c.type == "import_spec_list" else [c])]:
            if spec.type == "import_spec":
                path, name = text(spec.child_by_field_name("path"), self.source).strip('"'), spec.child_by_field_name("name")
                last = [part for part in path.split("/") if not re.fullmatch(r"v\d+", part)][-1]  # math/rand/v2 is package rand
                alias = text(name, self.source) if name is not None else last
                self.imports[alias] = path, f'import {alias} "{path}"' if alias != path.rsplit("/", 1)[-1] else f'import "{path}"'


class _Made:
    """What each exported type has: the methods another package can call or an interface can ask for."""

    def __init__(self, files: list[_File]) -> None:
        self._specs: dict[_Name, list[tuple[_File, Node]]] = {}
        self._methods: dict[_Name, list[tuple[_File, Node]]] = {}
        self._asked: set[_Name] = set()  # methods without export that an interface of their package asks for
        for file in files:
            for name, spec in file.specs.items():
                self._specs.setdefault((file.where, name), []).append((file, spec))
                asked = part(spec, "type").named_children if part(spec, "type").type == "interface_type" else ()
                self._asked |= {(file.where, file._name(m)) for m in asked if m.type == "method_elem" and name[:1].isupper()}
            for receiver, methods in file.methods.items():
                self._methods.setdefault((file.where, receiver), []).extend((file, m) for m in methods)

    def declarations(self, file: _File, name: str, spec: Node, asks: bool) -> list[str]:
        """A type with its methods, and the types without export that it embeds with theirs."""
        out, todo, seen = [], [(file, name, spec, asks)], {name}
        while todo:
            file, name, spec, asks = todo.pop()
            made_of = part(spec, "type")
            if spec.type == "type_alias" or made_of.type == "interface_type":
                out.append(f"type {file.type_line(spec, [])}")
            else:
                declared = self._specs[file.where, name]
                embedded = [f.line(e.start_byte, e.end_byte) for f, s in declared for e in f.embedded(s)]
                own = [file.line(f.start_byte, f.end_byte) for f in file._fields(spec)] if asks else []
                same = len({part(s, "type").type for _file, s in declared}) == 1
                struct = made_of.type == "struct_type"
                out.append(
                    f"type {file.type_line(spec, list(dict.fromkeys([*own, *embedded]))) if struct or same else f'{name} struct{{}}'}"
                )
                out += dict.fromkeys(
                    f.head(m, m)
                    for f, m in self._methods.get((file.where, name), ())
                    if f._name(m)[:1].isupper() or (file.where, f._name(m)) in self._asked
                )
            for f, s in self._specs[file.where, name]:
                for inner in map(f.embedded_name, f.embedded(s)):
                    if not inner[:1].isupper() and inner not in seen and (found := self._specs.get((file.where, inner))):
                        seen.add(inner)
                        todo.append((*found[0][:1], inner, found[0][1], False))
        return out


if __name__ == "__main__":
    FACTS.write_text(json.dumps(read_release(Path(sys.argv[1])), indent=1) + "\n")
