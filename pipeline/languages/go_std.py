"""What the standard library exports, as Go source without bodies: types with their fields and methods, functions, variables.

Generics hand the caller's own types back: `sync.OnceValue(open)().Close()` calls a method of the module. An interface says
which methods of a module's type a place depends on: `var r io.Reader = file`, or `http.Client{Transport: retry}`, where a
struct's field asks for the interface, or `http.Handle("/", home)`, where a parameter does. And a type of the module that
embeds one of the library has its methods: `struct{ *net.TCPConn }` is a `net.Conn`. And what a function gives says whose a name is:
`w := httptest.NewRecorder(); w.Header()` is no call of the project's `Header`.
`go_std.json` holds every exported type with all of its exported fields and methods, and each type without export that one embeds
with its own; every exported function; and every exported variable with its type. Parameters have no names there.
Every package is listed, so a type that is not here is not of the standard library. All of it is taken from the source of
the Go release it names, and nothing of it enters the graph. To write it again:

    python -m pipeline.languages.go_std "$(go env GOROOT)"
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Iterable
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING

from pipeline.languages.engine import Grammar, LanguageSpec, text
from pipeline.languages.go_build import build_condition, build_rank, head_of
from pipeline.languages.go_parse import parse_go, part
from pipeline.languages.go_types import GO_BASIC_TYPES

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


def read_release(goroot: Path) -> dict:
    """The release's name, and the declarations of each package another module can import."""
    grammar = Grammar(LanguageSpec(id="go", extensions=frozenset({".go"}), grammar_module="tree_sitter_go", queries=()))
    files: list[_File] = []
    beside: list[_File] = []  # of the packages that no module can import, whose values some variables have
    places: set[str] = set()
    names: dict[str, str] = {}
    for path in sorted((goroot / "src").rglob("*.go")):
        where = path.relative_to(goroot / "src").parent
        closed = {"cmd", "vendor", "testdata", "builtin"} & set(where.parts)  # no module can import these, nor `internal`
        if not (closed or path.name.endswith("_test.go") or any(part.startswith(("_", ".")) for part in path.parts)):
            source = path.read_bytes()
            head, name, _cgo = head_of(source.decode())
            condition = _short(build_condition(path.name, head))
            inside = "internal" in where.parts
            if not inside:
                places.add(where.as_posix())
            if build_rank(condition):  # not what only `-tags` compiles, such as a script
                (beside if inside else files).append(_File(where.as_posix(), parse_go(grammar, source).root_node, source, condition))
                names |= {where.as_posix(): name} if not inside else {}
    made, values = _Made(files), _Values([*beside, *files])
    variables: dict[_File, list[str]] = {}
    for file in files:
        for name, node in file.values.items():
            if name[:1].isupper() and node.type == "var_spec" and (found := values.type_of(file, node)) is not None:
                variables.setdefault(file, []).append(f"var {name} {found}")
    packages: dict[str, dict[str, set[str]]] = {place: {} for place in places}  # import path -> declaration -> its conditions
    for file in files:
        for line in (*file.declarations(made), *variables.get(file, ())):
            packages[file.where].setdefault(line, set()).add(file.condition)
    imports: dict[str, set[str]] = {}
    for file in files:
        imports.setdefault(file.where, set()).update(file.used)
    return {
        "release": (goroot / "VERSION").read_text().split()[0],
        "names": {path: name for path, name in sorted(names.items()) if name != path.rsplit("/", 1)[-1]},  # not the last part of the path
        "packages": {
            path: {
                condition: "\n".join([*_needed(imports.get(path, set()), lines), *sorted(lines)])
                for condition, lines in sorted(_by_build(found).items())
            }
            for path, found in sorted(packages.items())
        },
    }


def _short(condition: str) -> str:
    """A build_condition that asks for some tags and nothing else, each of them once: the comment and the name of a file often say the same."""
    said = condition.replace("(", "").replace(")", "").split(" && ")
    return " && ".join(dict.fromkeys(said)) if all(re.fullmatch(r"[\w.]+", tag) for tag in said) else condition


def _needed(imports: Iterable[str], lines: Iterable[str]) -> list[str]:
    """The import lines whose package these declarations name."""
    named = set(re.findall(r"\b(\w+)\.", "\n".join(lines)))
    return sorted(line for line in imports if (line.split()[1] if line.count(" ") > 1 else line.split("/")[-1].split('"')[-2]) in named)


def _by_build(found: dict[str, set[str]]) -> dict[str, list[str]]:
    """The declarations of a package by their build_condition, which counts only where a name has several."""
    said: dict[str, list[str]] = {}
    for line in found:
        said.setdefault(line[: m.end()] if (m := _DECLARED.match(line)) is not None else line, []).append(line)
    out: dict[str, list[str]] = {"": []}
    for lines in said.values():
        apart: dict[str, set[str]] = {}
        for line in sorted(lines):
            other, whole = next(((other, both) for other in apart if (both := _one_struct(other, line)) is not None), ("", line))
            apart[whole] = found[line] | apart.pop(other, set())
        for line, builds in apart.items():
            each = builds if len(apart) > 1 else {""}
            out.setdefault("" if "" in each else " || ".join(sorted(each)), []).append(line)
    return out


_FIELD = re.compile(r"((?:\w+, )*\w+) (.+)")  # names, and their type
_NUMBER = re.compile(r"(?:\*|\[\w*\])*(?:u?int(?:8|16|32|64)?|uintptr|byte)")


def _one_struct(one: str, other: str) -> str | None:
    """One declaration for those of two builds, with the fields of both: `syscall.Stat_t` is written for each of forty machines. Only where the
    types of a field differ by their numbers alone, whose size nobody asks for; else None."""
    (name, _, inside), (same, _, beside) = (line.partition(" struct{") for line in (one, other))
    if name != same or not inside or not beside or "{" in inside + beside:
        return None
    fields: dict[str, str] = {}
    for each in filter(None, (*inside[:-1].split("; "), *beside[:-1].split("; "))):
        names, of = m.groups() if (m := _FIELD.fullmatch(each)) is not None else (each, "")  # an embedded type has no other name
        for field in names.split(", "):
            if fields.setdefault(field, of) != of and not (_NUMBER.fullmatch(of) and _NUMBER.fullmatch(fields[field])):
                return None
    return f"{name} struct{{{'; '.join(f'{field} {of}'.strip() for field, of in fields.items())}}}"


_Name = tuple[str, str]  # import path, type


#: The type of a constant without one (Go spec, "Constants"), by its node.
_DEFAULT_TYPES = {
    "int_literal": "int",
    "float_literal": "float64",
    "imaginary_literal": "complex128",
    "rune_literal": "rune",
    "interpreted_string_literal": "string",
    "raw_string_literal": "string",
    "true": "bool",
    "false": "bool",
}


_TYPE_WORDS = {"func", "map", "chan", "struct", "interface"}


class _Values:
    """What the variables of the library are, from how each is declared."""

    def __init__(self, files: list[_File]) -> None:
        self._declared: dict[_Name, list[tuple[_File, Node]]] = {}  # variables and functions, of each build
        self._methods: dict[tuple[str, str, str], list[tuple[_File, Node]]] = {}
        for file in files:
            for name, node in file.values.items():
                self._declared.setdefault((file.where, name), []).append((file, node))
            for of, methods in file.methods.items():
                for method in methods:
                    self._methods.setdefault((file.where, of, file._name(method)), []).append((file, method))

    def type_of(self, file: _File, node: Node) -> str | None:
        """The type that a variable is written with, or has from its value. None where it is not the same in each build, and where another
        package gives a type that needs the name of that package."""
        where, said = self._given(file, node, ()) or ("", "")
        return said if said and (where == file.where or set(re.findall(r"[^\W\d]\w*", said)) <= GO_BASIC_TYPES | _TYPE_WORDS) else None

    def _given(self, file: _File, node: Node | None, way: tuple[int, ...]) -> tuple[str, str] | None:
        """The type of an expression or of a declaration, and the package that its names are of."""
        if node is None or node.id in way:
            return None
        way = (*way, node.id)
        if node.type == "var_spec":
            if (written := node.child_by_field_name("type")) is not None:
                return self._written(file, written)
            values = node.child_by_field_name("value")
            return self._given(file, values.named_children[0], way) if values is not None and len(values.named_children) == 1 else None
        if node.type in ("function_declaration", "method_declaration"):  # not called: `var Open = open`
            if node.child_by_field_name("type_parameters") is not None:
                return None
            start, body = part(node, "parameters").start_byte, node.child_by_field_name("body")
            return file.where, f"func{file.line(start, body.start_byte if body is not None else node.end_byte)}"
        if node.type == "unary_expression" and node.children[0].type == "&":
            of = self._given(file, node.child_by_field_name("operand"), way)
            return (of[0], f"*{of[1]}") if of is not None else None
        if node.type in ("composite_literal", "type_conversion_expression"):
            return self._written(file, part(node, "type"))
        if node.type == "func_literal":
            return file.where, file.head(node, node)
        if node.type == "call_expression":
            return self._alike(self._result(at, found) for at, found in self._meant(file, part(node, "function"), way))
        if node.type in ("identifier", "selector_expression"):
            return self._alike(self._given(at, found, way) for at, found in self._meant(file, node, way))
        return (file.where, basic) if (basic := _DEFAULT_TYPES.get(node.type)) is not None else None

    @staticmethod
    def _alike(found: Iterable[tuple[str, str] | None]) -> tuple[str, str] | None:
        """What each build says, if all say the same."""
        each = set(found)
        return each.pop() if len(each) == 1 else None

    @staticmethod
    def _written(file: _File, node: Node) -> tuple[str, str]:
        return file.where, file.line(node.start_byte, node.end_byte)

    def _result(self, file: _File, function: Node) -> tuple[str, str] | None:
        """The one result of a function; None for a variable that holds one, and where the call decides (`must[T any](x T) T`)."""
        result = function.child_by_field_name("result")
        if result is None or function.type == "var_spec" or function.child_by_field_name("type_parameters") is not None:
            return None
        if result.type == "parameter_list":  # `(fd Handle)`
            each = result.named_children
            if len(each) != 1 or len(each[0].children_by_field_name("name")) > 1:
                return None
            result = part(each[0], "type")
        return self._written(file, result)

    def _meant(self, file: _File, node: Node, way: tuple[int, ...]) -> list[tuple[_File, Node]]:
        """The declarations of `name`, `package.Name` or `variable.Method`, of each build."""
        if node.type == "identifier":
            return self._declared.get((file.where, text(node, file.source)), [])
        if node.type != "selector_expression":
            return []
        on, name = part(node, "operand"), text(part(node, "field"), file.source)
        if on.type != "identifier":
            return []
        if (package := file.imports.get(text(on, file.source))) is not None:
            return self._declared.get((package[0], name), [])
        where, of = self._given(file, on, way) or ("", "")
        return self._methods.get((where, of.removeprefix("*"), name), [])


def _bare(root: Node, source: bytes) -> bytes:
    """The source with blanks for what says nothing of a type: comments, which would take what follows on one line with them, the tags of
    fields, and the names of parameters, receivers and results. Where two of these share one type the names are `_`. Function bodies stay."""
    out, todo = bytearray(source), [(root, root.type)]
    while todo:
        n, inside = todo.pop()
        said = b"" if n.type == "comment" or (inside == "field_declaration" and n.type.endswith("string_literal")) else None
        if inside in ("parameter_declaration", "variadic_parameter_declaration") and n.type == "identifier":
            listed = n.parent.parent.named_children if n.parent is not None and n.parent.parent is not None else []
            said = b"_" if any(len(each.children_by_field_name("name")) > 1 for each in listed) else b""
        if said is not None:
            out[n.start_byte : n.end_byte] = said.ljust(n.end_byte - n.start_byte)
        elif n.type != "block":
            todo += ((child, n.type) for child in n.named_children)
    return bytes(out)


class _File:
    """One source file: the exported declarations worth keeping, each on one line, without a body."""

    def __init__(self, where: str, root: Node, source: bytes, condition: str) -> None:
        self.where, self.source, self.condition = where, _bare(root, source), condition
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
            if node.type == "function_declaration" and self._name(node)[:1].isupper():
                self.functions.append(node)

    def declarations(self, made: _Made) -> list[str]:
        """The types, each with its methods, and the functions."""
        types = [line for name, spec in self.types.items() for line in made.declarations(self, name, spec)]
        return [*types, *(self.head(f, f) for f in self.functions)]

    def head(self, start: Node, f: Node) -> str:
        """The text from a node to the body of the function it is in."""
        body = f.child_by_field_name("body")
        return self.line(start.start_byte, body.start_byte if body is not None else f.end_byte)

    def _name(self, node) -> str:
        return text(node.child_by_field_name("name"), self.source)

    def _receiver(self, method) -> str:
        return text(method.child_by_field_name("receiver"), self.source).split("[")[0].split()[-1].strip("(*)")

    def line(self, start: int, end: int) -> str:
        return self._on_one(self.source[start:end])

    def _field_line(self, field: Node) -> str:
        """A field, also one with a struct written in place: there the end of a line parts the fields."""
        out, at, todo = b"", field.start_byte, list(field.named_children)
        ends = []
        while todo:
            n = todo.pop()
            ends += [n.end_byte] if n.type == "field_declaration" else []
            todo += n.named_children
        for end in sorted(ends):
            out, at = out + self.source[at:end] + b"; ", end
        return self._on_one(out + self.source[at : field.end_byte])

    def _on_one(self, source: bytes) -> str:
        line = re.sub(r"(?<=\() |,? (?=\))| (?=,)", "", " ".join(source.decode().split()))
        used = set(re.findall(r"\b(\w+)\.", line))
        self.used |= {told for name, (_path, told) in self.imports.items() if name in used}
        return line

    def _fields(self, spec) -> list:
        """The exported fields of a struct."""
        return [f for f in self._all_fields(spec) if self._field_name(f)[:1].isupper()]

    def _all_fields(self, spec) -> list:
        made_of = spec.child_by_field_name("type")
        bodies = made_of.named_children if made_of.type == "struct_type" else []
        return [f for body in bodies for f in body.named_children if f.type == "field_declaration"]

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

    def declarations(self, file: _File, name: str, spec: Node) -> list[str]:
        """A type with its methods, and the types without export that it embeds with theirs."""
        out, todo, seen = [], [(file, name, spec)], {name}
        while todo:
            file, name, spec = todo.pop()
            made_of = part(spec, "type")
            if spec.type == "type_alias" or made_of.type == "interface_type":
                out.append(f"type {file.type_line(spec, [])}")
            else:
                declared = self._specs[file.where, name]
                embedded = [f.line(e.start_byte, e.end_byte) for f, s in declared for e in f.embedded(s)]
                own = [file._field_line(f) for f in file._fields(spec)]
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
                        todo.append((found[0][0], inner, found[0][1]))
        return out


if __name__ == "__main__":
    FACTS.write_text(json.dumps(read_release(Path(sys.argv[1])), indent=1) + "\n")
