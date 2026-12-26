"""What the packages of a Go project offer: the names they declare, and the fields and methods that a value of a type has.

Read from the source alone, so that two commits and a release are read the same way. A type has what it declares, what the types it
embeds give it, and what the type has that it stands for (Go spec, "Struct types", "Interface types", "Selectors", "Alias
declarations"). An embedded type may be of another package: of the project, of a module that go.mod names, or of the standard library.
"""

from __future__ import annotations

from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import count
from pathlib import Path, PurePosixPath
from posixpath import normpath
from typing import TYPE_CHECKING

from pipeline.languages.engine import text
from pipeline.languages.go_build import build_condition, build_rank, head_of, is_read
from pipeline.languages.go_modules import ModFile, OtherModules, module_path, oldest_go, read_mod_file
from pipeline.languages.go_parse import FUNCTIONS, go_grammar, in_scope, names_declared, parse_go, part, type_param_nodes
from pipeline.languages.go_std import std_declarations, std_name
from pipeline.languages.go_types import ERROR_METHODS, GO_BASIC_TYPES, TYPE_ALIASES, UNKNOWN, array_length, unquoted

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
    of_pointer: bool = False  # a method that a pointer to the type has and its value has not (Go spec, "Method sets")


_NONE: Mapping[str, str] = {}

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
    by_pointer: bool = field(default=False, compare=False)  # `struct{ *B }`


@dataclass(frozen=True)
class Meaning:
    """What a name can be used as: a type, a function, or another value. A function has the types of its type parameters, of what
    it takes and of what it gives, each as the words it is written with; a word that names a type is a Link."""

    kind: str  # "type", "function", "constant" (without a type of its own), "value"; "" where it is not known
    parts: tuple[tuple[tuple[str | Link, ...], ...], ...] = ()  # of a type: ((what it is made of,),)
    from_: Link | None = None  # `var Price = prices.Of`: what it is the same as
    is_alias: bool = False  # of a type: `type any = interface{}`
    parameters: int = 0  # of a type: how many type parameters it has, which are `$0`, `$1` in its parts
    typed: tuple[str | Link, ...] = field(default=(), compare=False)  # the type of a value where the text says it; what a type is made of


# a word of a type: a sign or a word of the language (`[`, `map`), one of its types (`int`), or the place and name of a declared one
SIGN, BASIC, NAMED = "sign", "basic", "named"
EMBEDDED = "embedded"  # the sign before a type in an interface: which methods it brings the words of the interface do not say
Word = tuple[str, str]
Written = tuple[Word, ...]  # a type


@dataclass(frozen=True)
class Spelled:
    """What a name can be used as, with every type by the place that declares it: see Meaning."""

    kind: str
    bounds: tuple[Written, ...] = ()
    takes: tuple[Written, ...] = ()
    gives: tuple[Written, ...] = ()


_BRACKETS = {"[": 1, "(": 1, "{": 1, "]": -1, ")": -1, "}": -1}


def behind_brackets(written: Written, at: int) -> int:
    """The place behind the brackets that open at a place."""
    depth = 0
    for i in range(at, len(written)):
        how, word = written[i]
        depth += _BRACKETS.get(word, 0) if how == SIGN else 0
        if not depth:
            return i + 1
    return len(written)


def arguments(written: Written) -> tuple[list[Written], Written]:
    """The type arguments that some words begin with, `[int, string]`, and the words behind them; no argument where they begin otherwise."""
    if written[:1] != ((SIGN, "["),):
        return [], written
    found, start, i, end = [], 1, 1, behind_brackets(written, 0)
    while i < end:
        if written[i] in ((SIGN, ","), (SIGN, "]")):
            found.append(written[start:i])
            start = i + 1
        i = behind_brackets(written, i) if written[i][1] in ("[", "(", "{") else i + 1
    return [each for each in found if each], written[end:]


def behind_type(written: Written, at: int) -> int:
    """The place behind the type that begins at a place."""
    if at >= len(written):
        return at
    how, word = written[at]
    if how != SIGN or word.startswith("$"):
        return behind_brackets(written, at + 1) if how == NAMED and written[at + 1 : at + 2] == ((SIGN, "["),) else at + 1
    if word == "(" and written[at + 1 : at + 2] == ((SIGN, ")"),):  # a function: type parameters, what it takes, what it gives
        return behind_brackets(written, behind_brackets(written, at + 2))
    if word in ("struct", "interface"):
        return behind_brackets(written, at + 1)
    if word == "map":
        return behind_type(written, behind_brackets(written, at + 1))
    if word == "[":
        return behind_type(written, behind_brackets(written, at))
    return behind_brackets(written, at) if word == "(" else behind_type(written, at + 1)  # `*`, `chan`, `<-`, `~`, `...`


def stand_for(asked: Written, given: Written) -> dict[int, Written] | None:
    """Which types the type parameters of ``asked`` stand for where a value of the type ``given`` is handed over (Go spec, "Type
    unification"); None where no choice makes the two the same."""
    found: dict[int, Written] = {}
    at = 0
    for how, word in asked:
        if how == SIGN and word[:1] == "$" and word[1:].isdigit():
            end = behind_type(given, at)
            if end == at or found.setdefault(int(word[1:]), given[at:end]) != given[at:end]:
                return None
            at = end
        elif given[at : at + 1] == ((how, word),):
            at += 1
        else:
            return None
    return found if at == len(given) else None


def with_arguments(written: Written, args: Sequence[Written]) -> Written:
    """A type with the arguments for its type parameters (Go spec, "Instantiations"); a parameter stays where its argument is not known."""
    means = {(SIGN, f"${i}"): arg for i, arg in enumerate(args) if arg}
    return tuple(one for word in written for one in means.get(word, (word,)))


@dataclass(frozen=True)
class Syntax:
    """The tree of a file, and for the place of each name in it the node that declares it in the function around; None for none."""

    root: Node
    source: bytes
    bound: dict[int, Node | None]
    words: Callable[[Node], tuple[str | Link, ...]] = field(compare=False)  # of a type that is written in it


@dataclass(eq=False)
class Package:
    """What the files of one folder declare, in all builds together."""

    at: str  # a folder of the project, or what ``outside`` makes of an import path
    name: str = ""
    clause: Place | None = None  # where the name stands
    names: dict[str, Place] = field(default_factory=dict)
    members: dict[str, dict[str, Member]] = field(default_factory=dict)  # of each type, those that it declares itself
    links: dict[str, dict[Link, None]] = field(default_factory=dict)
    builds: dict[str, dict[str, Place]] = field(default_factory=dict)  # `Open`, `File.Close` -> the build_condition of each declaration
    gives: dict[str, set[str]] = field(default_factory=dict)  # `Open`, `File.Close` -> the types and functions here that say what one gets
    unreadable: dict[str, Place] = field(default_factory=dict)  # each word in what a syntax error spoils
    means: dict[str, dict[str, Meaning]] = field(default_factory=dict)  # `Open`, `File.Close` -> what it is, by the build_condition
    interfaces: set[str] = field(default_factory=set)
    values: dict[str, set[str]] = field(default_factory=dict)  # each name that a `const` or a `var` declares -> the files in which one does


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
    by_pointer: bool = False  # whether a pointer was embedded on the way: then a value has all methods behind it


_STEPS = count(1)


def outside(path: str) -> str:
    """How a package is called that is not the project's, by its import path, as Go's compiler writes it where two have one name:
    `"log".Logger`. No folder is called so: a project may have a folder `log` of its own."""
    return f'"{path}"'


def read_package(at: str, files: Iterable[tuple[str, bytes]], called: str = "", *, tests: bool = False) -> Package:
    """The files of a folder as one package, as others import it: without its tests and the programs beside it. Or all of the
    package that is ``called`` so, a program too, as its own files see it; its ``tests`` see what they declare as well."""
    out = Package(at)
    for path, source in files:
        head, name, cgo = head_of(source.decode(errors="replace"))
        condition = build_condition(path, head, cgo)
        if not is_read(path) or (path.endswith("_test.go") and not tests) or (name != called if called else name == "main"):
            continue
        if not called and not build_rank(condition):  # only `-tags` compiles it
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


def values_of(source: bytes) -> list[str]:
    """The names that the `const` and `var` of one file give its package."""
    declared = (
        decl for decl in parse_go(go_grammar(), source).root_node.named_children if decl.type in ("const_declaration", "var_declaration")
    )
    specs = (spec for decl in declared for spec in _specs(decl, "const_spec", "var_spec"))
    return [said for spec in specs for name in spec.children_by_field_name("name") if (said := text(name, source)) != "_"]


class _File:
    def __init__(self, path: str, source: bytes, package: Package, condition: str) -> None:
        self.path, self.source, self.package, self.condition = path, source, package, condition
        self.own: dict[str, str] = {}  # the type parameters of the type that is being read, each by its place
        self.root = parse_go(go_grammar(), source).root_node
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
                self._means(text(part(decl, "name"), self.source), self._function(decl))
                self._gives(text(part(decl, "name"), self.source), decl.child_by_field_name("result"))
            elif decl.type == "method_declaration":
                if (receiver := _receiver(decl)) is not None:
                    self._member(
                        text(receiver, self.source), part(decl, "name"), decl, with_receiver=True, of_pointer=_is_of_pointer(receiver)
                    )
                    self._means(f"{text(receiver, self.source)}.{text(part(decl, 'name'), self.source)}", self._function(decl))
                    self._gives(
                        f"{text(receiver, self.source)}.{text(part(decl, 'name'), self.source)}", decl.child_by_field_name("result")
                    )
            elif decl.type in ("const_declaration", "var_declaration"):
                for spec in _specs(decl, "const_spec", "var_spec"):
                    names, written = spec.children_by_field_name("name"), spec.child_by_field_name("type")
                    values = spec.child_by_field_name("value")
                    for i, name in enumerate(names):
                        self._declare(name, decl)
                        self.package.values.setdefault(text(name, self.source), set()).add(self.path)
                        value = values.named_children[i] if values is not None and len(values.named_children) == len(names) else None
                        self._means(text(name, self.source), self._value(written, value, constant=spec.type == "const_spec"))
                        kind = written or _made_by(value)
                        if kind is not None and kind.type == "struct_type":
                            self._made_of(text(name, self.source), kind, MADE_LIKE)
                        elif kind is not None:
                            self._gives(text(name, self.source), kind)
            elif decl.type == "type_declaration":
                for spec in _specs(decl, "type_spec", "type_alias"):
                    name = part(spec, "name")
                    self._declare(name, spec)
                    self.own, _constraints = self._parameters(spec)
                    made, is_alias = self.words_of(part(spec, "type"), self.own), spec.type == "type_alias"
                    self._means(text(name, self.source), Meaning("type", ((made,),), None, is_alias, len(self.own), made))
                    self._made_of(text(name, self.source), part(spec, "type"), STANDS_FOR if spec.type == "type_alias" else MADE_LIKE)
                    self.own = {}

    def _place(self, name: Node, inside: Node) -> Place:
        return Place(self.path, name.start_point[0] + 1, inside.start_point[0] + 1)

    def _declare(self, name: Node, inside: Node) -> None:
        said, place = text(name, self.source), self._place(name, inside)
        self.package.names.setdefault(said, place)
        self.package.builds.setdefault(said, {}).setdefault(self.condition, place)

    def _means(self, name: str, meaning: Meaning) -> None:
        self.package.means.setdefault(name, {}).setdefault(self.condition, meaning)

    def _value(self, written: Node | None, value: Node | None, *, constant: bool = False) -> Meaning:
        """What a variable, a constant or a field is, by its type or by what it is given. It may hold a function where a type with a
        name or a call says which."""
        typed = self._type_of(written, value)
        if constant:
            return Meaning("constant" if written is None else "value", typed=typed)
        if (function := written or value) is not None and function.type in ("function_type", "func_literal"):
            return self._function(function)
        if written is None and value is not None and value.type in ("identifier", "selector_expression"):
            package = value.child_by_field_name("operand") if value.type == "selector_expression" else None
            named = part(value, "field") if package is not None else value
            return Meaning("value", from_=self._to(text(package, self.source) if package is not None else "", named))
        kind = written or value
        named_type = (
            written is not None
            and written.type in ("type_identifier", "qualified_type", "generic_type")
            and text(written, self.source) not in GO_BASIC_TYPES
        )
        return Meaning(
            ""
            if kind is None or named_type or (written is None and not kind.type.endswith("_literal") and kind.type != "unary_expression")
            else "value",
            typed=typed,
        )

    def _type_of(self, written: Node | None, value: Node | None) -> tuple[str | Link, ...]:
        """The words of a value's type: as it is written, or by the literal that it is given, `Order{}` or `&Order{}`."""
        if written is not None:
            return self.words_of(written, self.own)
        pointer = value is not None and value.type == "unary_expression"
        made = value.child_by_field_name("operand") if value is not None and pointer else value
        if made is None or made.type != "composite_literal":
            return ()
        return (*(("*",) if pointer else ()), *self.words_of(part(made, "type"), self.own))

    def _to(self, package: str, name: Node) -> Link:
        return Link(STANDS_FOR, package, text(name, self.source), self.imports, self._place(name, name))

    def _parameters(self, decl: Node) -> tuple[dict[str, str], list[Node]]:
        """The type parameters of a declaration, each with the word that stands for it, whatever name it has, and their constraints.
        Those that a method declares itself come before those of its type, which have none here: a call writes only the first."""
        named = sorted(type_param_nodes(decl, self.source), key=lambda each: each[1] is None)
        words = {text(name, self.source): f"${i}" for i, (name, _constraint) in enumerate(named)}
        return words, [constraint for _name, constraint in named if constraint is not None]

    def _function(self, function: Node, around: Mapping[str, str] = _NONE) -> Meaning:
        """What a function takes and gives, without the names it has for them: two that differ in these alone are used alike.
        ``around``: the type parameters of the declaration that it stands in."""
        own, bounds = self._parameters(function)
        own = {**self.own, **around, **own}
        result = function.child_by_field_name("result")
        gives = (
            self._taken(result, own) if result is not None and result.type == "parameter_list" else [result] if result is not None else []
        )
        takes = self._taken(part(function, "parameters"), own)
        return Meaning(
            "function",
            tuple(tuple(each if isinstance(each, tuple) else self.words_of(each, own) for each in some) for some in (bounds, takes, gives)),
        )

    def _taken(self, listed: Node, own: dict[str, str]) -> list[tuple[str | Link, ...]]:
        """The type of each parameter in a list; `a, b int` are two."""
        out = []
        for one in listed.named_children:
            if (written := one.child_by_field_name("type")) is not None:
                many = ("...",) if one.type == "variadic_parameter_declaration" else ()
                out += [(*many, *self.words_of(written, own))] * max(1, len(one.children_by_field_name("name")))
        return out

    def words_of(self, written: Node, own: dict[str, str]) -> tuple[str | Link, ...]:
        """The words of a type, as `[]`, `map` and the types that it names: the same ones for two that are identical, however they are
        written (Go spec, "Type identity"). A length that is no plain number gets a sign that says so, `$ size`."""
        out: list[str | Link] = []
        todo = [written]
        while todo:
            at = todo.pop()
            if at.type == "qualified_type":
                out.append(self._to(text(part(at, "package"), self.source), part(at, "name")))
            elif at is written and at.type == "selector_expression":  # `time.Duration(n)`: the grammar does not know it for a type
                out.append(self._to(text(part(at, "operand"), self.source), part(at, "field")))
            elif at.type == "type_identifier":
                name = text(at, self.source)
                out.append(own.get(name) or self._to("", at))
            elif at.type in ("function_type", "func_literal", "function_declaration"):
                out += self._signature(at, own)
            elif at.type == "interface_type":  # in whatever order it names the methods
                asks = {text(part(each, "name"), self.source): each for each in at.named_children if each.type == "method_elem"}
                out += ["interface", "{"]
                for name in sorted(asks):
                    out += [name, *self._signature(asks[name], own)]
                for each in at.named_children:
                    out += [EMBEDDED, *self.words_of(each, own)] if each.type not in ("method_elem", "comment") else []
                out.append("}")
            elif at.type == "array_type":
                length = array_length(said := text(part(at, "length"), self.source))
                out += ["[", length if length != UNKNOWN else f"$ {said}", "]"]
                todo.append(part(at, "element"))
            elif at.type == "parenthesized_type" and not _says_which_channel(at):
                todo.append(at.named_children[0])
            elif at.type == "field_declaration":  # `A, B int` are two fields, and an empty tag is as none
                names, tag = at.children_by_field_name("name"), at.child_by_field_name("tag")
                label = unquoted(text(tag, self.source)) if tag is not None else ""
                made = [word for each in at.children if each not in (*names, tag) and each.type != "," for word in self.words_of(each, own)]
                made += [f'"{label}'] if label else []
                out += [word for name in names for word in (text(name, self.source), *made)] if names else made
            elif at.child_count and at.type != "comment":
                todo += reversed(at.children)
            elif at.type not in ("comment", ";"):  # a line ends a field as well
                out.append(text(at, self.source))
        return tuple(out)

    def _signature(self, function: Node, own: dict[str, str]) -> list[str | Link]:
        """The words of a function type: the names of what it takes say nothing."""
        return [word for some in self._function(function, own).parts for one in (("(",), *some, (")",)) for word in one]

    def _gives(self, name: str, written: Node | None) -> None:
        """The names of this package that say what somebody is given."""
        if written is not None:
            self.package.gives.setdefault(name, set()).update(text(word, self.source) for word in _given(written))

    def _member(self, of: str, name: Node, inside: Node, *, with_receiver: bool = False, of_pointer: bool = False) -> None:
        member = Member(self._place(name, inside), (self.package.at, of), with_receiver, of_pointer)
        self.package.members.setdefault(of, {}).setdefault(text(name, self.source), member)
        self.package.builds.setdefault(f"{of}.{text(name, self.source)}", {}).setdefault(self.condition, member.place)

    def _made_of(self, name: str, written: Node, how: str) -> None:
        if written.type == "struct_type":
            for body in written.named_children:
                for decl in body.named_children:
                    names = decl.children_by_field_name("name") if decl.type == "field_declaration" else []
                    for each in names:
                        self._member(name, each, decl)
                        self._means(f"{name}.{text(each, self.source)}", self._value(part(decl, "type"), None))
                        self._gives(f"{name}.{text(each, self.source)}", part(decl, "type"))
                        self._holds(f"{name}.{text(each, self.source)}", part(decl, "type"))
                    if decl.type == "field_declaration" and not names:
                        self._embedded(name, part(decl, "type"), decl)
        elif written.type == "interface_type":
            self.package.interfaces.add(name)
            for decl in written.named_children:
                if decl.type == "method_elem":
                    self._member(name, part(decl, "name"), decl)
                    self._means(f"{name}.{text(part(decl, 'name'), self.source)}", self._function(decl))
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
        named = self._link(name, written, EMBEDS, decl, by_pointer=any(c.type == "*" for c in decl.children))
        if named is not None:
            self._member(name, named, decl)
            self._means(f"{name}.{text(named, self.source)}", Meaning("", typed=self.words_of(written, self.own)))

    def _link(self, name: str, written: Node, how: str, inside: Node, *, by_pointer: bool = False) -> Node | None:
        """Notes the type that is written there, if it is one with a name, and gives that name."""
        at: Node | None = written
        while at is not None and at.type in ("pointer_type", "parenthesized_type", "generic_type"):
            at = at.child_by_field_name("type") or next(iter(at.named_children), None)
        if at is None or at.type not in ("type_identifier", "qualified_type"):
            return None
        named = part(at, "name") if at.type == "qualified_type" else at
        package = text(part(at, "package"), self.source) if at.type == "qualified_type" else ""
        link = Link(how, package, text(named, self.source), self.imports, self._place(named, inside), by_pointer)
        self.package.links.setdefault(name, {}).setdefault(link)
        return named


def _specs(decl: Node, *kinds: str) -> Iterator[Node]:
    """The parts of a declaration, one or a group in parentheses."""
    for child in decl.named_children:
        if child.type in kinds:
            yield child
        elif child.type.endswith("_spec_list"):
            yield from _specs(child, *kinds)


def _says_which_channel(inner: Node) -> bool:
    """Whether parentheses say whose an arrow is: `chan (<-chan T)` is another type than `chan<- chan T` (Go spec, "Channel types")."""
    around = inner.parent
    if around is None or around.type != "channel_type" or any(each.type == "<-" for each in around.children):
        return False
    return inner.named_children[0].type == "channel_type" and inner.named_children[0].children[0].type == "<-"


def _receiver(decl: Node) -> Node | None:
    """The name of the type in `func (s *Stack[T]) Push()`."""
    at = next((c for c in part(decl, "receiver").named_children if c.type == "parameter_declaration"), None)
    while at is not None and at.type != "type_identifier":
        at = at.child_by_field_name("type") or next(iter(at.named_children), None)
    return at


def _is_of_pointer(receiver: Node) -> bool:
    """Whether the name of the type stands behind a `*` in `func (s *Stack[T]) Push()`."""
    at = receiver.parent
    while at is not None and at.type != "parameter_declaration":
        if at.type == "pointer_type":
            return True
        at = at.parent
    return False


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


def _below(folder: str, path: str) -> str:
    """Where a path leads from a folder of the project; `../x` for outside of it."""
    at = normpath(PurePosixPath(folder, path))
    return "" if at == "." else at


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
        self._seen: dict[tuple[str, str, bool], Package] = {}
        self._syntax: dict[str, Syntax] = {}
        self._imported: dict[str, Package | None] = {}
        self._members: dict[tuple[Package, str], Members] = {}

    @cached_property
    def _written(self) -> dict[str, str]:
        """What each go.mod and go.work says, by its path."""
        return {path: self._read(path).decode(errors="replace") for path in self._mod_files}

    @cached_property
    def modules(self) -> dict[str, str]:
        """The path of each module of the project -> its folder."""
        said = {path.rpartition("/")[0]: module_path(text) for path, text in self._written.items() if path.endswith("go.mod")}
        return {module: folder for folder, module in said.items() if module}

    @property
    def folders(self) -> Collection[str]:
        """Those with Go files."""
        return self._files.keys()

    def written_at(self, place: Place) -> str:
        """A declaration as it is written, without the body of a function; "" where the source is not the project's."""
        if place.path.rpartition("/")[0] not in self._files or place.path not in self._files[place.path.rpartition("/")[0]]:
            return ""
        syntax = self.syntax(place.path)
        for decl in syntax.root.named_children:
            if decl.type in ("function_declaration", "method_declaration") and part(decl, "name").start_point[0] + 1 == place.line:
                body = decl.child_by_field_name("body")
                said = syntax.source[decl.start_byte : body.start_byte if body is not None else decl.end_byte]
                return " ".join(said.decode(errors="replace").split())
        lines = syntax.source.decode(errors="replace").split("\n")
        return lines[place.line - 1].partition("//")[0].strip().removesuffix("{").rstrip()

    def folders_of(self, module: str) -> list[str]:
        """The folders whose Go files belong to the module of a folder: not those below the go.mod of another one."""
        return [folder for folder in self._files if self.module_around(folder) == module]

    def module_around(self, folder: str) -> str | None:
        """The folder of the module that a folder belongs to; None where no go.mod stands above it."""
        around = (folder, *("" if str(above) == "." else str(above) for above in PurePosixPath(folder).parents))
        return next((each for each in around if each in self.modules.values()), None)

    def requires(self, module: str) -> dict[str, str]:
        """The other modules that the go.mod in a folder asks for -> their versions."""
        return self._says(_below(module, "go.mod")).requires

    def _says(self, path: str) -> ModFile:
        return read_mod_file(self._written.get(path, ""))

    def reads_here(self, user: str, name: str, module: str) -> bool:
        """Whether the module in a folder (``user``) finds the one of a ``name`` in the folder ``module``: as its own files, by a `replace`, or by a
        go.work that has both. Otherwise it reads the version that is published. A name that no go.mod has any more leads nowhere, unless
        it is asked for (go.dev/ref/mod)."""
        if user == module and name in self.modules:
            return True
        own = self._says(_below(user, "go.mod"))
        joined = [(path.rpartition("/")[0], self._says(path)) for path in self._mod_files if path.endswith("go.work")]
        joined = [(at, work) for at, work in joined if user in {_below(at, each) for each in work.uses}]
        if name in self.modules and any(module in {_below(at, each) for each in work.uses} for at, work in joined):
            return True
        to = [_below(at, new) for at, file in ((user, own), *joined) for (old, _), (new, _) in file.replaces.items() if old == name]
        return module in to if to else name not in self.modules and name not in own.requires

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

    def seen_from(self, folder: str, called: str, path: str) -> Package:
        """The package of a folder as a file sees it: a test beside it sees what its other tests declare."""
        at = folder, called, path.endswith("_test.go") and path.rpartition("/")[0] == folder
        if at not in self._seen:
            self._seen[at] = read_package(folder, ((each, self._read(each)) for each in self._files.get(folder, ())), called, tests=at[2])
        return self._seen[at]

    def syntax(self, path: str) -> Syntax:
        """The syntax of a file, read once."""
        if path not in self._syntax:
            file = _File(path, self._read(path), Package(""), "")
            root, source = file.root, file.source
            bound: dict[int, Node | None] = {}
            declares: dict[int, Node] = {}
            for node, blocks in in_scope(root, source):
                if len(blocks) > 1 or node.type in FUNCTIONS:
                    declares |= {name.start_byte: name for name in names_declared(node)}
                if node.type in ("identifier", "type_identifier", "package_identifier"):
                    bound[node.start_byte] = next(
                        (block[name] for block in reversed(blocks[1:]) if (name := text(node, source)) in block), None
                    )
            bound |= {at: name for at, name in declares.items() if bound.get(at) is None}  # `price := 1` uses no other `price`
            self._syntax[path] = Syntax(root, source, bound, lambda written: file.words_of(written, {}))
        return self._syntax[path]

    def meanings(self, package: Package, name: str) -> dict[str, tuple[Package, Meaning]]:
        """What a name of the package, or a member `Order.Total` of a type, is in each build that has it, with the package that says
        so; what embeds or stands for the type counts as it is everywhere."""
        of, _, member = name.rpartition(".")
        if not of:
            return {condition: (package, meaning) for condition, meaning in package.means.get(name, {}).items()}
        found = self.members(package, of).found.get(member)
        if found is None:
            return {}
        at, owner = found.of
        home = self.home(package, at)
        said = home.means.get(f"{owner}.{member}", {}) if home is not None else {}
        if home is None or not said:
            return {"": (package, Meaning(""))}
        return (
            {condition: (home, meaning) for condition, meaning in said.items()}
            if found.of == (package.at, of)
            else {"": (home, next(iter(said.values())))}
        )

    def spelled(self, package: Package, meaning: Meaning) -> Spelled | None:
        """A meaning in words that are the same wherever it is written; None where that cannot be said here."""
        passed: set[tuple[Package, str]] = set()
        while (same := meaning.from_) is not None:
            target = self.target(package, same)
            said = next(iter(self.meanings(target, same.name).values()), None) if target is not None else None
            if (
                target is None or said is None or (target, same.name) in passed
            ):  # a variable set from itself, through others, does not compile
                return None
            passed.add((target, same.name))
            package, meaning = said
        if not meaning.kind:
            return None
        return Spelled(meaning.kind, *(tuple(self.written(package, each) for each in some) for some in meaning.parts))

    def written(self, package: Package, words: Iterable[str | Link], within: frozenset[tuple[Package, str]] = frozenset()) -> Written:
        """A type in words that are the same wherever it is written. ``within``: the aliases it is part of; one of itself does not compile."""
        done: list[Written] = []  # from the last word on, as the arguments of a type stand behind it
        for word in reversed(tuple(words)):
            means, parameters = self._word(package, word, within)
            if parameters:  # `type Row[K, V any] = Cart[V]`: what it stands for, with its arguments
                args, behind = arguments(tuple(one for some in reversed(done) for one in some))
                means, done = with_arguments(means, args), [behind]
            done.append(means)
        return tuple(one for some in reversed(done) for one in some)

    def _word(self, package: Package, word: str | Link, within: frozenset[tuple[Package, str]]) -> tuple[Written, int]:
        """A type by the place that declares it, an alias by what it stands for, with the number of type parameters that are open in that."""
        if isinstance(word, str):
            return ((SIGN, word),), 0
        passed = set(within)
        while (target := self.target(package, word)) is not None:
            if not word.package and word.name not in target.names and word.name in GO_BASIC_TYPES:
                same = TYPE_ALIASES.get(word.name, word.name).split()
                return tuple((SIGN, one) for one in same) if len(same) > 1 else ((BASIC, same[0]),), 0
            alias, at = next((link for link in target.links.get(word.name, ()) if link.how == STANDS_FOR), None), (target, word.name)
            means = target.means.get(word.name, {}).values()
            meant = {(meaning.parts[0][0], meaning.parameters) if meaning.is_alias else ((), 0) for meaning in means}
            said, parameters = next(iter(meant)) if len(meant) == 1 else ((), 0)
            if at not in passed and said and (alias is None or len(said) > 1 or parameters):  # `type any = interface{}`
                return self.written(target, said, within | {at}), parameters
            if alias is None or at in passed or any(meaning.parameters for meaning in means):
                return ((NAMED, f"{target.at}.{word.name}"),), 0
            passed.add(at)
            package, word = target, alias
        return ((NAMED, f"{outside(self._path_of(word))}.{word.name}"),), 0

    def _path_of(self, link: Link) -> str:
        """The import path of a package whose source is not on this machine. What a plain import is called stands in that source: mostly it is
        a part of the path, `github.com/go-kit/log`, `gopkg.in/yaml.v3`. Where no path has the name, that alone is known."""
        plain = []
        for alias, path in link.imports:
            if alias == link.package:
                return path
            if not alias and self.imported(path) is None:
                plain.append(path)
        likely = [path for path in plain if link.package in path.split("/")[-2:]] or [path for path in plain if link.package in path]
        return "|".join(sorted(likely)) or f"?{link.package}"

    def home(self, package: Package, at: str) -> Package | None:
        """The package that ``Package.at`` names, as ``package`` sees it: itself with its tests."""
        return package if at == package.at else self.at(at)

    def at(self, at: str) -> Package | None:
        """The package that ``Package.at`` names; None where its source is not on this machine."""
        path = at.strip('"')
        return self.package(at) if at in self._files else self.imported(path) if at == outside(path) else None

    def can_be_one(self, one: Written, other: Written) -> bool:
        """Whether two types can be the same, as far as this machine knows. An alias stands in the source of its package, and where that is
        nowhere here, another name proves no other type: `golang.org/x/net/context.Context` is Go's own one. No type of the project is one of these."""

        def alike(a: tuple[str, str], b: tuple[str, str]) -> bool:
            homes = [word.rpartition(".")[0] for _how, word in (a, b)]
            return a == b or (a[0] == b[0] == NAMED and all(at[:1] == '"' for at in homes) and None in map(self.at, homes))

        return len(one) == len(other) and all(map(alike, one, other))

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
            return read_package(outside(path), ((f"{name}.go", f"package {name}\n{source}\n".encode()) for source in std.values()))
        for folder in (each.rpartition("/")[0] for each in self._mod_files):  # beside a go.work as well
            if (vendored := "/".join(filter(None, (folder, "vendor", path)))) in self._files:
                return read_package(outside(path), ((each, self._read(each)) for each in self._files[vendored]))
        files = self._others.files(path)
        return read_package(outside(path), ((file.name, file.read_bytes()) for file in files)) if files else None

    def target(self, package: Package, link: Link) -> Package | None:
        """The package that declares what a link names; None where its source is not on this machine."""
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
        targets = ((self.target(package, link), link.name) for link in package.links.get(name, ()))
        return any(at is None or member in self.members(at, of).found for at, of in targets)

    def members(self, package: Package, name: str) -> Members:
        """The fields and methods that a value of a type has: each from the least depth, and none where two stand at that depth."""
        if (package, name) not in self._members:
            self._members[package, name] = self._members_of(package, name)
        return self._members[package, name]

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
                        had = replace(found, of_pointer=False) if step.by_pointer and found.of_pointer else found
                        here.setdefault(member, {}).setdefault(step.way, (had, step.in_every_build))
                links = at.links.get(step.name, {})
                alike = step.in_every_build and len({link.place.path for link in links}) < 2  # else each file is for another build
                for link in links:
                    if (target := self.target(at, link)) is None:
                        out.elsewhere.append(f"{link.package}.{link.name}")
                    elif link.how == EMBEDS:
                        behind = step.by_pointer or link.by_pointer
                        deeper.append(_Step(target, link.name, way=next(_STEPS), in_every_build=alike, by_pointer=behind))
                    else:
                        whole = step.with_receiver and link.how != MADE_LIKE
                        inner = _Step(target, link.name, whole, step.way, alike, step.by_pointer)
                        level += [inner] if inner not in level else []
            seen.update((step.package.at, step.name, step.with_receiver) for step in level)
            for member, ways in here.items():
                if member not in taken and sum(sure for _found, sure in ways.values()) < 2:
                    out.found[member] = next(iter(ways.values()))[0]
            taken.update(here)
            level = deeper
        return out
