"""What the packages of a Go project offer: the names they declare, and the fields and methods that a value of a type has.

Read from the source alone, so that two commits and a release are read the same way. A type has what it declares, what the types it
embeds give it, and what the type has that it stands for (Go spec, "Struct types", "Interface types", "Selectors", "Alias
declarations"). An embedded type may be of another package: of the project, of a module that go.mod names, or of the standard library.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from functools import cache, cached_property
from itertools import count
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from pipeline.languages.engine import Grammar, text
from pipeline.languages.go_build import build_condition, build_rank, head_of
from pipeline.languages.go_modules import OtherModules, module_path, oldest_go, read_mod_file
from pipeline.languages.go_parse import parse_go, part
from pipeline.languages.go_std import std_declarations, std_fields, std_name
from pipeline.languages.go_types import ERROR_METHODS

if TYPE_CHECKING:
    from tree_sitter import Node


@dataclass(frozen=True)
class Place:
    """Where a name is declared: its line, and the line where the declaration starts that it stands in, with others in a group."""

    path: str
    line: int
    group: int


@dataclass(frozen=True)
class Member:
    """A field or a method of a type. One that is declared with a receiver is not handed on by `type A B`."""

    place: Place
    of: tuple[str, str]  # the folder or import path, and the type, that declares it
    with_receiver: bool = False


# `struct{ B }`, `interface{ B }`, `type A = B`, `type A B`: only the first is a depth of its own (Go spec, "Selectors")
EMBEDS, ASKS_FOR, STANDS_FOR, MADE_LIKE = "embeds", "asks for", "stands for", "made like"


@dataclass(frozen=True)
class Link:
    """A type that another one is made of, as it is written there: `sum.Total` is the name `Total` of the package `sum`."""

    how: str
    package: str
    name: str
    imports: tuple[tuple[str, str], ...] = field(compare=False)  # of the file: (the name written before the path or "", the path)
    place: Place = field(compare=False)


@dataclass(eq=False)
class Package:
    """What the files of one folder declare, in all builds together."""

    at: str
    name: str = ""
    clause: Place | None = None  # where the name stands
    names: dict[str, Place] = field(default_factory=dict)
    members: dict[str, dict[str, Member]] = field(default_factory=dict)  # of each type, those that it declares itself
    links: dict[str, dict[Link, None]] = field(default_factory=dict)
    builds: dict[str, dict[str, Place]] = field(default_factory=dict)  # `Open`, `File.Close` -> the build_condition of each declaration
    gives: dict[str, set[str]] = field(default_factory=dict)  # `Open`, `File.Close` -> the types and functions here that say what one gets
    unreadable: dict[str, Place] = field(default_factory=dict)  # each word in what a syntax error spoils


_ERRORS = Package("", members={"error": {name: Member(Place("", 0, 0), ("", "error")) for name in ERROR_METHODS}})


@dataclass
class Members:
    """What a value of a type has, and what may hide more of it."""

    found: dict[str, Member] = field(default_factory=dict)
    elsewhere: list[str] = field(default_factory=list)  # the types it is made of whose source is not on this machine
    unreadable: dict[str, Place] = field(default_factory=dict)  # as in the packages that were looked at


@dataclass(frozen=True)
class _Step:
    """A type on the way from a value to a member of it."""

    package: Package
    name: str
    with_receiver: bool = True  # whether it hands on the methods that are declared for it
    way: int = 0  # by which embedded type of this depth
    in_every_build: bool = True


_STEPS = count(1)


@cache
def _grammar() -> Grammar:
    from pipeline.languages.go import SPEC  # not at the top: the plug-in imports much that a question about names does without

    return Grammar(SPEC)


def read_package(at: str, files: Iterable[tuple[str, bytes]]) -> Package:
    """The files of a folder as one package, without its tests and the programs beside it."""
    out = Package(at)
    for path, source in files:
        head, name, cgo = head_of(source.decode(errors="replace"))
        file, condition = path.rpartition("/")[2], build_condition(path, head, cgo)
        if (
            name == "main" or file.endswith("_test.go") or file.startswith((".", "_")) or not build_rank(condition)
        ):  # only `-tags` compiles it
            continue
        if not out.name:
            out.name, out.clause = name, Place(path, len(head.split("\n")), len(head.split("\n")))
        _File(path, source, out, condition).read()
    for alias, links in out.links.items():  # a method may be declared on an alias: it is one of the type (`type A = B`, `func (A) M()`)
        for link in links:
            own = out.members.get(alias, {})
            if own and link.how == STANDS_FOR and not link.package and link.name in out.names:
                out.members.setdefault(link.name, {}).update({n: m for n, m in own.items() if m.with_receiver})
    return out


class _File:
    def __init__(self, path: str, source: bytes, package: Package, condition: str) -> None:
        self.path, self.source, self.package, self.condition = path, source, package, condition
        self.root = parse_go(_grammar(), source).root_node
        specs = [s for d in self.root.named_children if d.type == "import_declaration" for s in _specs(d, "import_spec")]
        self.imports = tuple(
            (text(alias, source) if (alias := s.child_by_field_name("name")) is not None else "", text(part(s, "path"), source).strip('"`'))
            for s in specs
        )

    def read(self) -> None:
        for broken in (child for child in self.root.children if child.has_error or child.is_error):
            for word in _words(broken):
                self.package.unreadable.setdefault(text(word, self.source), self._place(word, broken))
        for decl in self.root.named_children:
            if decl.type == "function_declaration":
                self._declare(part(decl, "name"), decl)
                self._gives(text(part(decl, "name"), self.source), decl.child_by_field_name("result"))
            elif decl.type == "method_declaration":
                if (receiver := _receiver(decl)) is not None:
                    self._member(text(receiver, self.source), part(decl, "name"), decl, with_receiver=True)
                    self._gives(
                        f"{text(receiver, self.source)}.{text(part(decl, 'name'), self.source)}", decl.child_by_field_name("result")
                    )
            elif decl.type in ("const_declaration", "var_declaration"):
                for spec in _specs(decl, "const_spec", "var_spec"):
                    names, written = spec.children_by_field_name("name"), spec.child_by_field_name("type")
                    values = spec.child_by_field_name("value")
                    for i, name in enumerate(names):
                        self._declare(name, decl)
                        value = values.named_children[i] if values is not None and len(values.named_children) == len(names) else None
                        kind = written or _made_by(value)
                        if kind is not None and kind.type == "struct_type":
                            self._made_of(text(name, self.source), kind, MADE_LIKE)
                        elif kind is not None:
                            self._gives(text(name, self.source), kind)
            elif decl.type == "type_declaration":
                for spec in _specs(decl, "type_spec", "type_alias"):
                    name = part(spec, "name")
                    self._declare(name, spec)
                    self._made_of(text(name, self.source), part(spec, "type"), STANDS_FOR if spec.type == "type_alias" else MADE_LIKE)

    def _place(self, name: Node, inside: Node) -> Place:
        return Place(self.path, name.start_point[0] + 1, inside.start_point[0] + 1)

    def _declare(self, name: Node, inside: Node) -> None:
        said, place = text(name, self.source), self._place(name, inside)
        self.package.names.setdefault(said, place)
        self.package.builds.setdefault(said, {}).setdefault(self.condition, place)

    def _gives(self, name: str, written: Node | None) -> None:
        """The names of this package that say what somebody is given."""
        if written is not None:
            self.package.gives.setdefault(name, set()).update(text(word, self.source) for word in _given(written))

    def _member(self, of: str, name: Node, inside: Node, *, with_receiver: bool = False) -> None:
        member = Member(self._place(name, inside), (self.package.at, of), with_receiver)
        self.package.members.setdefault(of, {}).setdefault(text(name, self.source), member)
        self.package.builds.setdefault(f"{of}.{text(name, self.source)}", {}).setdefault(self.condition, member.place)

    def _made_of(self, name: str, written: Node, how: str) -> None:
        if written.type == "struct_type":
            for body in written.named_children:
                for decl in body.named_children:
                    names = decl.children_by_field_name("name") if decl.type == "field_declaration" else []
                    for each in names:
                        self._member(name, each, decl)
                        self._gives(f"{name}.{text(each, self.source)}", part(decl, "type"))
                        self._holds(f"{name}.{text(each, self.source)}", part(decl, "type"))
                    if decl.type == "field_declaration" and not names:
                        self._embedded(name, part(decl, "type"), decl)
        elif written.type == "interface_type":
            for decl in written.named_children:
                if decl.type == "method_elem":
                    self._member(name, part(decl, "name"), decl)
                    self._gives(f"{name}.{text(part(decl, 'name'), self.source)}", decl.child_by_field_name("result"))
                elif decl.type == "type_elem" and decl.named_child_count == 1:  # `int | string` embeds nothing
                    inner = decl.named_children[0]
                    self._made_of(name, inner, ASKS_FOR) if inner.type == "interface_type" else self._link(name, inner, ASKS_FOR, decl)
        else:
            self._gives(name, written)
            self._link(name, written, how, written)

    def _holds(self, name: str, written: Node) -> None:
        """What the value of a field `Order.Items` is made of, or each of the values in it: read as a type of that name."""
        while (
            inner := next((found for f in ("element", "value") if (found := written.child_by_field_name(f)) is not None), None)
        ) is not None or (
            written.type in ("pointer_type", "parenthesized_type") and (inner := next(iter(written.named_children), None)) is not None
        ):
            written = inner
        self._made_of(name, written, STANDS_FOR) if written.type == "struct_type" else self._link(name, written, STANDS_FOR, written)

    def _embedded(self, name: str, written: Node, decl: Node) -> None:
        """An embedded type is a field of its own name too."""
        named = self._link(name, written, EMBEDS, decl)
        if named is not None:
            self._member(name, named, decl)

    def _link(self, name: str, written: Node, how: str, inside: Node) -> Node | None:
        """Notes the type that is written there, if it is one with a name, and gives that name."""
        at: Node | None = written
        while at is not None and at.type in ("pointer_type", "parenthesized_type", "generic_type"):
            at = at.child_by_field_name("type") or next(iter(at.named_children), None)
        if at is None or at.type not in ("type_identifier", "qualified_type"):
            return None
        named = part(at, "name") if at.type == "qualified_type" else at
        package = text(part(at, "package"), self.source) if at.type == "qualified_type" else ""
        link = Link(how, package, text(named, self.source), self.imports, self._place(named, inside))
        self.package.links.setdefault(name, {}).setdefault(link)
        return named


def _specs(decl: Node, *kinds: str) -> Iterator[Node]:
    """The parts of a declaration, one or a group in parentheses."""
    for child in decl.named_children:
        if child.type in kinds:
            yield child
        elif child.type.endswith("_spec_list"):
            yield from _specs(child, *kinds)


def _receiver(decl: Node) -> Node | None:
    """The name of the type in `func (s *Stack[T]) Push()`."""
    at = next((c for c in part(decl, "receiver").named_children if c.type == "parameter_declaration"), None)
    while at is not None and at.type != "type_identifier":
        at = at.child_by_field_name("type") or next(iter(at.named_children), None)
    return at


def _made_by(value: Node | None) -> Node | None:
    """What says the type of a simple value: `file{}`, `&file{}`, `open()`."""
    if value is not None and value.type == "unary_expression":
        value = value.child_by_field_name("operand")
    if value is not None and value.type in ("composite_literal", "call_expression"):
        return value.child_by_field_name("type" if value.type == "composite_literal" else "function")
    return None


def _given(written: Node) -> Iterator[Node]:
    """The names of this package's types, and of a function that is called, that say what somebody gets with a value of the type
    that is written there. Not those of a parameter: its name is none of a type, and nobody outside can write a function that
    takes a type they cannot name (Go spec, "Exported identifiers")."""
    todo: list[Node | None] = [written]
    while todo:
        at = todo.pop()
        if at is None or at.type in ("qualified_type", "selector_expression"):  # of another package
            continue
        if at.type in ("type_identifier", "identifier"):
            yield at
        elif at.type in ("function_type", "method_elem"):
            todo.append(at.child_by_field_name("result"))
        elif at.type in ("parameter_declaration", "field_declaration"):  # `parameter`: in a list of results
            todo.append(at.child_by_field_name("type"))
        elif at.type == "array_type":
            todo.append(at.child_by_field_name("element"))
        else:
            todo += at.named_children


def _words(node: Node) -> Iterator[Node]:
    todo = [node]
    while todo:
        at = todo.pop()
        if at.named_child_count:
            todo += at.named_children
        elif at.type.endswith("identifier"):
            yield at


class Surface:
    """The packages of a project at one commit. Each is read on the first question about it. ``root``: where they are checked out."""

    def __init__(self, root: Path | None, paths: Iterable[str], read: Callable[[str], bytes]) -> None:
        self.root, self._read = root, read
        self._files: dict[str, list[str]] = {}  # folder -> its Go files
        self._mod_files: list[str] = []
        for path in paths:
            if path.endswith(".go"):
                self._files.setdefault(path.rpartition("/")[0], []).append(path)
            elif (at := PurePosixPath(path)).name in ("go.mod", "go.work") and not {"vendor", "testdata"} & set(at.parts):
                self._mod_files.append(path)
        self._packages: dict[str, Package] = {}
        self._imported: dict[str, Package | None] = {}
        self._members: dict[tuple[str, str], Members] = {}

    @cached_property
    def _written(self) -> dict[str, str]:
        """What each go.mod and go.work says, by its path."""
        return {path: self._read(path).decode(errors="replace") for path in self._mod_files}

    @cached_property
    def modules(self) -> dict[str, str]:
        """The path of each module of the project -> its folder."""
        said = {path.rpartition("/")[0]: module_path(text) for path, text in self._written.items() if path.endswith("go.mod")}
        return {module: folder for folder, module in said.items() if module}

    def folders_of(self, module: str) -> list[str]:
        """The folders whose Go files belong to the module of a folder: not those below the go.mod of another one."""
        return [folder for folder in self._files if self.module_around(folder) == module]

    def module_around(self, folder: str) -> str | None:
        """The folder of the module that a folder belongs to; None where no go.mod stands above it."""
        around = (folder, *("" if str(above) == "." else str(above) for above in PurePosixPath(folder).parents))
        return next((each for each in around if each in self.modules.values()), None)

    def requires(self, module: str) -> dict[str, str]:
        """The other modules that the go.mod in a folder asks for -> their versions."""
        return read_mod_file(self._written["/".join(filter(None, (module, "go.mod")))]).requires

    @cached_property
    def _others(self) -> OtherModules:
        return OtherModules(self.root, {path.rpartition("/")[0]: text for path, text in self._written.items()})

    def oldest_go(self, folder: str) -> int:
        """The N of the oldest Go 1.N that the module of a folder allows; 0 when no go.mod says."""
        around = [folder, *map(str, PurePosixPath(folder).parents)]
        said = (self._written.get("go.mod" if above in ("", ".") else f"{above}/go.mod") for above in around)
        return next((oldest_go(written) for written in said if written is not None), 0)

    def package(self, folder: str) -> Package:
        if folder not in self._packages:
            self._packages[folder] = read_package(folder, ((path, self._read(path)) for path in self._files.get(folder, ())))
        return self._packages[folder]

    def imported(self, path: str) -> Package | None:
        """The package of an import path; None where its source is not on this machine."""
        if path not in self._imported:
            self._imported[path] = self._find(path)
        return self._imported[path]

    def _find(self, path: str) -> Package | None:
        parts = path.split("/")
        for n in range(len(parts), 0, -1):  # the module with the longest path that holds the package
            folder = self.modules.get("/".join(parts[:n]))
            if folder is not None:
                below = "/".join(filter(None, (folder, *parts[n:])))
                return self.package(below) if below in self._files else None
        if (std := std_declarations().get(path)) is not None:
            name = std_name(path)
            found = read_package(path, ((f"{name}.go", f"package {name}\n{source}\n".encode()) for source in std.values()))
            for name, fields in std_fields().get(path, {}).items():
                found.members.setdefault(name, {}).update({field: Member(Place(path, 0, 0), (path, name)) for field in fields.split()})
            return found
        for folder in self.modules.values():
            if (vendored := "/".join(filter(None, (folder, "vendor", path)))) in self._files:
                return self.package(vendored)
        files = self._others.files(path)
        return read_package(path, ((file.name, file.read_bytes()) for file in files)) if files else None

    def _target(self, package: Package, link: Link) -> Package | None:
        if not link.package:
            if link.name == "error" and link.name not in package.names:
                return _ERRORS
            around = (self.imported(path) for alias, path in link.imports if alias == ".")
            return package if link.name in package.names else next((p for p in around if p is not None and link.name in p.names), package)
        named = [path for alias, path in link.imports if alias == link.package]
        plain = [path for alias, path in link.imports if not alias]
        # a plain import has the name that stands in the package, which mostly is the last part of the path
        for path in named or sorted(plain, key=lambda path: link.package not in path.split("/")[-2:]):
            found = self.imported(path)
            if found is not None and (named or found.name == link.package):
                return found
        return None

    def given(self, package: Package) -> dict[str, str]:
        """The types without export that others are given nevertheless, each with an exported name that gives it."""
        out: dict[str, str] = {}
        todo, seen = [(name, name) for name in package.names if name[:1].isupper()], set()
        while todo:
            name, by = todo.pop(0)
            if name in seen or name not in package.names:
                continue
            seen.add(name)
            todo += ((each, by) for each in sorted(package.gives.get(name, ())))
            if name in package.members or name in package.links:
                if not name[:1].isupper():
                    out[name] = by
                for member, found in self.members(package, name).found.items():
                    if member[:1].isupper() and found.of[0] == package.at:
                        gives = package.gives.get(f"{found.of[1]}.{member}", ())
                        todo += ((each, by if by != name else f"{name}.{member}") for each in sorted(gives))
        return out

    def is_given(self, package: Package, name: str, member: str) -> bool:
        """Whether one of the types that a type embeds or stands for has a member, whatever the type declares itself."""
        targets = ((self._target(package, link), link.name) for link in package.links.get(name, ()))
        return any(at is None or member in self.members(at, of).found for at, of in targets)

    def members(self, package: Package, name: str) -> Members:
        """The fields and methods that a value of a type has: each from the least depth, and none where two stand at that depth."""
        if (package.at, name) not in self._members:
            self._members[package.at, name] = self._members_of(package, name)
        return self._members[package.at, name]

    def _members_of(self, package: Package, name: str) -> Members:
        out = Members()
        level, seen, taken = [_Step(package, name)], set(), set()
        while level:
            here: dict[str, dict[int, tuple[Member, bool]]] = {}  # member -> by which ways it is had, and whether in every build
            deeper: list[_Step] = []
            for step in level:  # which grows
                at, passed = step.package, (step.package.at, step.name, step.with_receiver)
                if passed in seen:
                    continue
                out.unreadable |= at.unreadable
                for member, found in at.members.get(step.name, {}).items():
                    if step.with_receiver or not found.with_receiver:
                        here.setdefault(member, {}).setdefault(step.way, (found, step.in_every_build))
                links = at.links.get(step.name, {})
                alike = step.in_every_build and len({link.place.path for link in links}) < 2  # else each file is for another build
                for link in links:
                    if (target := self._target(at, link)) is None:
                        out.elsewhere.append(f"{link.package}.{link.name}")
                    elif link.how == EMBEDS:
                        deeper.append(_Step(target, link.name, way=next(_STEPS), in_every_build=alike))
                    else:
                        whole = step.with_receiver and link.how != MADE_LIKE
                        inner = _Step(target, link.name, whole, step.way, alike)
                        level += [inner] if inner not in level else []
            seen.update((step.package.at, step.name, step.with_receiver) for step in level)
            for member, ways in here.items():
                if member not in taken and sum(sure for _found, sure in ways.values()) < 2:
                    out.found[member] = next(iter(ways.values()))[0]
            taken.update(here)
            level = deeper
        return out
