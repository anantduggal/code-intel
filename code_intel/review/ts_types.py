"""Whether two types of TypeScript are one, whatever they are called: with ``type Id = string`` an ``Id`` is a ``string``, and with
``interface Row { id: string }`` a ``Row`` is ``{ id: string }``.

Both are read side by side, each as its side of the change has it. A name that both use, from the same place, is one type, as it is where nobody
touched the signature: what changed below it is told where it changed. Else it is opened: an alias, or an interface without a base, stands for what
it says. A class, an enum and one that several declarations make stand for themselves, and so does a name of a package. ``typeof schema`` and
``Status.On`` are not worked out: they are the same where the constant or the enum is.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from functools import cached_property
from pathlib import Path
from types import MappingProxyType
from typing import Any, NamedTuple

from code_intel.review.linemap import Diff
from code_intel.review.snapshot import tracked_at
from code_intel.review.sources import WORKTREE, read_blob
from code_intel.review.ts_names import DEFAULT, TsFiles, module_in
from code_intel.review.wording import COMMENTS, says
from pipeline.languages.of_file import suffix
from pipeline.scan import read_file
from pipeline.ts_modules import ModuleResolver
from pipeline.ts_scopes import parameters, pattern_names

_DECLARE = frozenset({
    "type_alias_declaration", "interface_declaration", "class_declaration", "abstract_class_declaration", "enum_declaration", "type_parameter",
})  # fmt: skip
_AROUND = frozenset({"type_annotation", "parenthesized_type", "default_type"})
_OBJECTS = frozenset({"object_type", "interface_body"})
_OF_A_TYPE = frozenset({"function_type", "constructor_type", "method_signature", "call_signature", "construct_signature"})
_SAY_ALL = frozenset({"literal_type", "predefined_type"})  # ``"open"``, ``string``: there is no name in it
_TAKEN = ("required_parameter", "optional_parameter")
_VALUES = frozenset({"identifier", "shorthand_property_identifier"})  # ``schema`` of ``typeof schema``
_Place = tuple[str, str]  # the file that declares a name, what an import says, or "" where no import brings it; and the name there


class _Side(TsFiles):
    """The TypeScript files of a project on one side of a change."""

    def __init__(self, repo: Path, sha: str) -> None:
        self._repo, self._sha = repo, sha
        files = {path for path in tracked_at(repo, sha) if suffix(path) in TsFiles.extensions}
        self._resolver = ModuleResolver(repo, files)
        self.numbers: dict[tuple[Any, ...], int] = {}  # of the types that were looked at
        super().__init__(files, self._text, self._leads)

    def _text(self, path: str) -> str:
        source = read_file(self._repo, path) if self._sha == WORKTREE else read_blob(self._repo, self._sha, path)
        return (source or b"").decode("utf-8", "replace")

    def _leads(self, path: str, specifier: str) -> str | None:
        found = self._resolver.resolve(specifier, path)
        return found.path if found is not None else None


class Sides:
    """The TypeScript files of a project, as they were before a change and as they are after it."""

    def __init__(self, repo: Path, diff: Diff) -> None:
        self.repo, self.diff = repo, diff

    @cached_property
    def before(self) -> _Side:
        return _Side(self.repo, self.diff.base)

    @cached_property
    def after(self) -> _Side:
        return _Side(self.repo, self.diff.head)

    def went(self, was: _Place, now: _Place) -> bool:
        """Whether a name stands no more where it stood, and does in another file."""
        return was[1] == now[1] and self.before.states(*was) and not self.after.states(*was) and self.after.states(*now)


class _Called(NamedTuple):
    on: str  # the module before it: ``shop`` in ``shop.Row``
    name: str
    given: list[Any]


class _Home(NamedTuple):
    module: str  # the file that declares it, or what the import says where none of the project does
    name: str
    declaration: Any | None  # None where it is not here, or several come together


@dataclass(frozen=True)
class _Type:
    node: Any
    path: str
    side: _Side
    given: tuple[tuple[str, _Type], ...] = ()  # what the parameters of the type that it stands in are here: ``T`` of ``Maybe<string>``
    opened: tuple[tuple[Any, Any], ...] = ()  # the declarations that were opened to come here, each with what it was given
    is_taken: bool = False  # it is what a parameter takes: only there an interface is one with the object it says (it fits no ``Record``)

    @cached_property
    def key(self) -> int:
        """One number on its side for the same place with the same given. Written out, what is given in what is given doubles at each step."""
        n = self.node
        said = self.path, n.start_byte, n.end_byte, n.type, self.is_taken, tuple((name, one.key) for name, one in self.given)
        return self.side.numbers.setdefault(said, len(self.side.numbers))

    @cached_property
    def called(self) -> _Called | None:
        return _called(self.node)

    @cached_property
    def home(self) -> _Home | None:
        return _home(self, self.called) if self.called is not None else None

    def at(self, node: Any, *, is_given: bool = False) -> _Type:
        """A part of it. *is_given*: to a type that may do anything with it, as a function type does with what it takes."""
        return replace(self, node=node, is_taken=self.is_taken and not is_given and self.node.type not in _OF_A_TYPE)


class _Each(NamedTuple):
    """Each of the types that a value can have, also where a name stands for several, and by their names all that were met on the way to them."""

    types: list[_Type]
    names: dict[str, list[_Type]]


class Types:
    """The types that a function names, in its file as that *was* and as it is *now*: *had* and *has* are the function itself. *for_a_call*: as who
    calls it sees them, for whom a type parameter that only one side has is its default, where it has one."""

    def __init__(self, sides: Sides, was: str, now: str, had: Any = None, has: Any = None, *, for_a_call: bool = False) -> None:
        self._sides, self._was, self._now = sides, was, now
        self._beside: dict[int, int] = {had.id: has.id} if had is not None and has is not None else {}  # what stands where on both sides
        self._asks = _type_parameters(had), _type_parameters(has)
        self._given: list[tuple[tuple[str, _Type], ...]] = [(), ()]  # what the type parameters of the function are, as it was and as it is
        both = min(map(len, self._asks))
        for i, (asks, at) in enumerate(zip(self._asks, (self._old, self._new), strict=True)):
            for one in asks[both:] if for_a_call else ():
                if (default := one.child_by_field_name("value")) is not None:
                    self._given[i] = (*self._given[i], (_text(one.child_by_field_name("name")), _plain(at(default, is_taken=False))))
        self._said: dict[tuple[str, int, int], bool] = {}  # by the question: each caller of a function asks the same
        self._asked: dict[Any, bool] = {}  # of one question: what was found, or is taken for true until it is
        self._held: list[Any] = []  # what is true there, in the order in which it was asked

    def same(self, was: Any, now: Any, *, is_taken: bool = False) -> bool:
        """*is_taken*: it is the type of a parameter."""
        return self._ask(("same", was.id, now.id), lambda: self._is_same(self._old(was, is_taken), self._new(now, is_taken)))

    def says_one(self, was: Any, now: Any, *, is_taken: bool = False) -> bool:
        """The same, but for what is written in the same words: what changed below these is told where it changed. Only where the function has
        other type parameters the words can mean another."""
        had, has = self._asks
        return (says(was) == says(now) and _names(had) == _names(has)) or self.same(was, now, is_taken=is_taken)

    @cached_property
    def asks_no_other(self) -> bool:
        """Whether a call that writes no types means the same ones. One that only one side has stands in no type that both have, or that type is
        another one; and how many a call may write is counted there."""
        had, has = self._asks
        return not _change_places(_names(had), _names(has)) and all(self.same(was, now) for was, now in zip(had, has, strict=False))

    def widens(self, was: Any, now: Any) -> bool:
        """Whether the type of a parameter takes all that it took: ``number | string`` where it said ``number``, or an object that may have one key
        more."""

        def takes_all() -> bool:
            return self._all_in(
                self._old(was, True), self._new(now, True), lambda one, other: self._is_same(one, other) or self._takes(one, other)
            )

        return self._ask(("widens", was.id, now.id), takes_all)

    def can_be(self, kind: Any, words: Collection[str], *, is_new: bool) -> bool:
        """Whether a value of the type of a parameter can be one that is written as one of the *words*."""
        one = self._new(kind, True) if is_new else self._old(kind, True)
        return self._ask(("can be", kind.id, is_new), lambda: any(_text(each.node) in words for each in self._each(one).types))

    def _ask(self, about: tuple[str, int, int], question: Callable[[], bool]) -> bool:
        if about not in self._said:
            self._asked, self._held = {}, []
            try:
                self._said[about] = question()
            except RecursionError:  # one in the other, deeper than anybody writes: they are told as two
                self._said[about] = False
        return self._said[about]

    def _old(self, node: Any, is_taken: bool) -> _Type:
        return _Type(node, self._was, self._sides.before, self._given[0], is_taken=is_taken)

    def _new(self, node: Any, is_taken: bool) -> _Type:
        return _Type(node, self._now, self._sides.after, self._given[1], is_taken=is_taken)

    def _was_first(self, a: _Type, b: _Type) -> tuple[_Type, _Type]:
        return (a, b) if a.side is self._sides.before else (b, a)

    def _is_same(self, a: _Type, b: _Type) -> bool:
        a, b = self._was_first(_plain(a), _plain(b))
        pair = a.key, b.key
        if pair in self._asked:
            return self._asked[pair]
        before = len(self._held)
        self._asked[pair] = True  # a type that has itself in it is the same if all else is
        self._held.append(pair)
        if not (found := self._compare(a, b)):
            for one in self._held[before:]:  # what was found while this was taken for true
                del self._asked[one]
            del self._held[before:]
            self._asked[pair] = False
        return found

    def _all_in(self, a: _Type, b: _Type, fits: Callable[[_Type, _Type], bool]) -> bool:
        """Whether each of the types that *a* stands for is one that *b* does. There can be hundreds: those that are written the same are asked
        first."""
        others, names = self._each(b)
        written: defaultdict[tuple[str, ...], list[_Type]] = defaultdict(list)
        for other in others:
            written[says(other.node)].append(other)
        with_names = [one for one in others if one.node.type not in _SAY_ALL]
        return all(
            any(fits(one, other) for other in written.get(says(one.node), ()))
            or any(fits(one, other) for other in (with_names if one.node.type in _SAY_ALL else others))
            for one in self._each(a, names).types
        )

    def _compare(self, a: _Type, b: _Type) -> bool:
        if self._is_one_name(a, b):
            return True
        if any(len(self._each(one).types) != 1 for one in (a, b)):
            return self._all_in(a, b, self._is_same) and self._all_in(b, a, self._is_same)
        if (opened := _opened(a)) is not None:
            return self._is_same(opened, b)
        if (opened := _opened(b)) is not None:
            return self._is_same(a, opened)
        if a.called is not None or b.called is not None:
            return False
        if a.node.type in _OBJECTS and b.node.type in _OBJECTS:
            return self._have_the_same(a, b)
        if _is_a_value(a.node) and _is_a_value(b.node):
            is_one = self._is_one_parameter(a.node, b.node)
            return is_one if is_one is not None else self._is_one_place(a, b, _place(a), _place(b))
        if not a.node.named_children or not b.node.named_children or "string" in a.node.type:
            return says(a.node) == says(b.node)
        return a.node.type == b.node.type and not _change_places(_taken(a.node), _taken(b.node)) and self._in_order(a, b)

    def _is_one_name(self, a: _Type, b: _Type) -> bool:
        """Whether both name the same type, and give it the same: then nobody looks into it, since what changed there is told there."""
        a, b = self._was_first(a, b)
        if a.called is None or b.called is None or len(a.called.given) != len(b.called.given):
            return False
        if a.home is None or b.home is None:
            is_one = a.home is b.home and self._is_one_parameter(a.node, b.node, is_type=True)
            is_one = a.called[:2] == b.called[:2] if is_one is None else is_one
        else:
            is_one = self._is_one_place(a, b, a.home[:2], b.home[:2])
        is_given = a.called[:2] != ("", "Array")  # a list only holds it
        given = zip(a.called.given, b.called.given, strict=True)
        return is_one and all(self._is_same(a.at(one, is_given=is_given), b.at(other, is_given=is_given)) for one, other in given)

    def _is_one_place(self, a: _Type, b: _Type, was: _Place, now: _Place) -> bool:
        """Whether *a* and *b* name the same place, or what stood there stands in another file now and is what it was: two files can each have had a
        ``Row`` of their own."""
        if was == now or not self._sides.went(was, now):
            return was == now
        had, has = ([_Type(n.parent, place[0], one.side) for n in one.side.at_the_top(*place)] for one, place in ((a, was), (b, now)))
        return len(had) == len(has) and all(self._is_same(one, other) for one, other in zip(had, has, strict=True))

    def _is_one_parameter(self, was: Any, now: Any, *, is_type: bool = False) -> bool | None:
        """Whether both name the same parameter, or type parameter, of functions that stand side by side, whatever it is called. None where none
        of the two is one of these."""
        had, has = _bound(was, is_type), _bound(now, is_type)
        if had is None or has is None:
            return None if had is has else False
        return (self._beside[had[0].id], had[1]) == (has[0].id, has[1]) if had[0].id in self._beside else None

    def _in_order(self, a: _Type, b: _Type, without: Collection[str] = ()) -> bool:
        self._beside[a.node.id] = b.node.id
        each_a, each_b = ([n for n in _parts(one.node) if n.type not in without] for one in (a, b))
        return len(each_a) == len(each_b) and all(self._is_same(a.at(one), b.at(other)) for one, other in zip(each_a, each_b, strict=True))

    def _have_the_same(self, a: _Type, b: _Type, *, can_have_more: bool = False) -> bool:
        """Whether two objects have the same members, in whichever order. *can_have_more*: whether the second takes what is one of the first, so
        what it has more, or lets out, can be left out."""
        left: defaultdict[str, list[Any]] = defaultdict(list)  # by their names: there can be hundreds
        for other in _members(b.node):
            left[_name_of(other)].append(other)
        for one in _members(a.node):
            found = next((other for other in left[_name_of(one)] if self._in_order(a.at(one), b.at(other), "?")), None)
            if found is None or (_is_optional(one) != _is_optional(found) and not (can_have_more and _is_optional(found))):
                return False
            left[_name_of(one)].remove(found)
        return all(can_have_more and _is_optional(other) for others in left.values() for other in others)

    def _takes(self, a: _Type, b: _Type) -> bool:
        a, b = (opened if (opened := _opened(one)) is not None else one for one in (a, b))
        return a.node.type in _OBJECTS and b.node.type in _OBJECTS and self._have_the_same(a, b, can_have_more=True)

    def _each(self, one: _Type, known: Mapping[str, list[_Type]] = MappingProxyType({})) -> _Each:
        """*known*: the names that the other side has. What is one of them is not among the types."""
        out = _Each([], {})  # a list, since of a thousand each stands in the next
        todo: list[tuple[_Type, tuple[Any, ...]]] = [(one, ())]
        while todo:
            at, seen = todo.pop()
            at = _plain(at)
            if at.node.type == "union_type":
                todo += [(at.at(n), seen) for n in reversed(_members(at.node))]
            elif at.key not in seen:  # ``type A = A | string`` is an error, and no end
                if at.home is not None:
                    if any(self._is_one_name(at, other) for other in known.get(at.home.name, ())):
                        continue
                    out.names.setdefault(at.home.name, []).append(at)
                opened = _opened(at)
                if opened is not None and ((inner := _plain(opened)).node.type == "union_type" or inner.called is not None):
                    todo.append((inner, (*seen, at.key)))
                else:
                    out.types.append(at)
        return out


def _plain(one: _Type) -> _Type:
    """Without the brackets around it, and what was given where it is a parameter of the type around it."""
    while True:
        node = one.node
        inner = [n for n in node.named_children if n.type not in COMMENTS]
        if inner and (node.type in _AROUND or (node.type in ("union_type", "intersection_type") and len(inner) == 1)):
            one = one.at(inner[0])
        elif node.type == "type_identifier" and (given := dict(one.given).get(_text(node))) is not None:
            one = given
        else:
            return one


def _called(node: Any) -> _Called | None:
    if node.type == "array_type":  # https://www.typescriptlang.org/docs/handbook/2/everyday-types.html#arrays
        return _Called("", "Array", _members(node))
    given = node.child_by_field_name("type_arguments") if node.type == "generic_type" else None
    named = node.child_by_field_name("name") if node.type == "generic_type" else node
    listed = _members(given) if given is not None else []
    if named.type == "nested_type_identifier":
        return _Called(_text(named.child_by_field_name("module")), _text(named.child_by_field_name("name")), listed)
    return _Called("", _text(named), listed) if named.type == "type_identifier" else None


def _is_a_value(node: Any) -> bool:
    """``schema`` of ``typeof schema``, and a module that is named where it is used: ``import("./cart")``."""
    return node.type in _VALUES or (node.type == "call_expression" and bool(module_in(node)))


def _place(one: _Type) -> _Place:
    """Where what a value in a type is comes from: a constant, or a module that is named where it is used."""
    side, path, name = one.side, one.path, _text(one.node)
    if one.node.type not in _VALUES:
        return side.home_of(path, module_in(one.node), "*")
    if side.states(path, name):
        return path, name
    specifier, there = side.imported(path, name)
    return side.home_of(path, specifier, there) if specifier else ("", name)


def _home(one: _Type, called: _Called) -> _Home | None:
    """What the name of a type means where it stands. None for a parameter of the function or the type around it."""
    side, path = one.side, one.path
    if not called.on and (around := _declared(side, path, called.name, one.node)) is not None:
        return None if around[0].type == "type_parameter" else _Home(path, called.name, around[0] if len(around) == 1 else None)
    first, _, within = called.on.partition(".")
    whole = [called.on, called.name]
    if side.states(path, first or called.name):  # ``Status.On`` of an enum, ``Shop.Item`` of a namespace
        return _Home(path, _dotted(whole), None)
    specifier, there = side.imported(path, first or called.name)
    if not specifier:
        return _Home("", _dotted(whole), None)
    if first and (within or there != "*"):
        module, name = side.home_of(path, specifier, there)
        # a package that is one namespace gives that as its default: ``React.ReactNode`` is the ``ReactNode`` of "react"
        named = "" if there == DEFAULT and module not in side.files else name
        return _Home(module, _dotted([named, within, called.name]), None)
    module, name = side.home_of(path, specifier, called.name if first else there)
    found = (_declared(side, module, name, None) or []) if module in side.files else []
    return _Home(module, name, found[0] if len(found) == 1 else None)


def _dotted(parts: Iterable[str]) -> str:
    return ".".join(filter(None, parts))


def _declared(side: TsFiles, path: str, name: str, at: Any | None) -> list[Any] | None:
    """The declarations of a type *name* in the innermost block that has *at* in it, or at the top of the file."""
    found = [(_block(n.parent), n.parent) for n in side.declared(path, name) if n.parent is not None and n.parent.type in _DECLARE]
    found = [
        (block, n)
        for block, n in found
        if (block.type == "program" if at is None else block.type == "program" or block.start_byte <= at.start_byte < block.end_byte)
    ]
    inner = max((block.start_byte for block, _ in found if block.type != "program"), default=None)
    return [n for block, n in found if (block.type == "program" if inner is None else block.start_byte == inner)] or None


def _block(declaration: Any) -> Any:
    """Where a declaration holds: the function or the type itself for one of its parameters."""
    around = declaration.parent.parent if declaration.type == "type_parameter" else declaration.parent
    while around.type in ("export_statement", "ambient_declaration"):
        around = around.parent
    return around


def _opened(one: _Type) -> _Type | None:
    """What a name stands for, with what is given to its parameters: ``string | null`` for ``Maybe<string>``. None where it stands for itself, or
    has itself in it with something else given, which would never end."""
    called, home = one.called, one.home
    if called is None or home is None or (declaration := home.declaration) is None:
        return None
    path = home.module
    if declaration.type == "type_alias_declaration":
        meaning = declaration.child_by_field_name("value")
    elif (
        one.is_taken and declaration.type == "interface_declaration" and all(n.type != "extends_type_clause" for n in declaration.children)
    ):
        meaning = declaration.child_by_field_name("body")
    else:
        return None
    asks = _type_parameters(declaration)
    if asks and meaning.type == "conditional_type":  # it is asked for each type of a union by itself, which nobody does here
        return None
    given: tuple[tuple[str, _Type], ...] = ()
    for i, parameter in enumerate(asks):
        default = parameter.child_by_field_name("value")
        if i >= len(called.given) and default is None:
            return None
        its = one.at(called.given[i], is_given=True) if i < len(called.given) else _Type(default, path, one.side, given, one.opened)
        given = (*given, (_text(parameter.child_by_field_name("name")), _plain(its)))
    at, keys = (path, declaration.start_byte), tuple(each.key for _, each in given)
    if len(called.given) > len(asks) or any(at == place and keys != had for place, had in one.opened):
        return None
    return _Type(meaning, path, one.side, given, (*one.opened, (at, keys)), one.is_taken)


def _members(kind: Any) -> list[Any]:
    return [n for n in kind.named_children if n.type not in COMMENTS]


def _name_of(member: Any) -> str:
    return "" if member.type == "index_signature" else _text(member.child_by_field_name("name")).strip("'\"")


def _parts(node: Any) -> list[Any]:
    """What it consists of, without the names that nobody can use: of a part of a tuple, and of the key in ``{ [key: string]: number }``."""
    around = node.parent if node.type == "rest_pattern" else node
    named = _name_in(around.child_by_field_name("name")) if around.type in ("index_signature", *_TAKEN) else None
    return [n for n in node.children if n.type not in (*COMMENTS, ",", ";") and n != named]


def _name_in(pattern: Any | None) -> Any | None:
    """The name in ``name`` and ``...name``; none where a parameter is taken apart."""
    if pattern is not None and pattern.type == "rest_pattern":
        pattern = pattern.named_children[0]
    return pattern if pattern is not None and pattern.type == "identifier" else None


def _taken(node: Any) -> list[str]:
    """The names of the parameters of a function, of its type parameters, or of the parts of a tuple; "" for one that has none."""
    if node.type == "type_parameters":
        return _names(_members(node))
    if node.type not in ("formal_parameters", "tuple_type"):
        return []
    return [_text(_name_in(n.child_by_field_name("pattern") or n.child_by_field_name("name"))) for n in _members(node)]


def _change_places(had: list[str], has: list[str]) -> bool:
    """Whether one has the name that another one had, or its own stands elsewhere now: ``(from, to)`` and ``(to, from)``."""
    return any(was != now and ((now and now in had) or (was and was in has)) for was, now in zip(had, has, strict=False))


def _bound(name: Any, is_type: bool) -> tuple[Any, int | str] | None:
    """The function that has a parameter of that name, or the declaration that has such a type parameter, and which one it is: its place, or in one
    that is taken apart its name."""
    said, around = _text(name), name.parent
    while around is not None:
        listed = _type_parameters(around) if is_type else parameters(around)
        for i, one in enumerate(listed):
            pattern = one.child_by_field_name("name" if is_type else "pattern") or one
            if _text(pattern if is_type else _name_in(pattern)) == said:
                return around, i
            names: set[str] = set()
            pattern_names(None if is_type else pattern, names)
            if said in names:
                return around, said
        around = around.parent
    return None


def _names(type_parameters: list[Any]) -> list[str]:
    return [_text(one.child_by_field_name("name")) for one in type_parameters]


def _type_parameters(declaration: Any | None) -> list[Any]:
    listed = declaration.child_by_field_name("type_parameters") if declaration is not None else None
    return [n for n in listed.named_children if n.type == "type_parameter"] if listed is not None else []


def _is_optional(member: Any) -> bool:
    return any(n.type == "?" for n in member.children)


def _text(node: Any) -> str:
    return (node.text or b"").decode("utf-8", "replace") if node is not None else ""
