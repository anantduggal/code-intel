"""Whether a line that uses a Go definition can go on using it when the definition is gone from its place.

A Go name belongs to its package, which is all files of a folder, not to a file: another file may declare it now, as an alias, as a
variable that holds the function, for one system only, or as something else. So each use is asked for itself, as its file sees it: a
use is a name in the syntax that is bound to the definition (Go spec, "Declarations and scope"), not a word on a line.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from fractions import Fraction
from functools import cached_property, partial
from typing import TYPE_CHECKING, TypeAlias

from code_intel.constants import NodeKind
from code_intel.models import Node
from code_intel.review.go_breaks import sides, where_taken
from pipeline.languages.engine import text
from pipeline.languages.go_build import Taken, build_condition, head_of, is_read, replaced, taken_away
from pipeline.languages.go_parse import Asking, imports_of, part, settled
from pipeline.languages.go_surface import (
    BASIC,
    EMBEDDED,
    NAMED,
    SIGN,
    STANDS_FOR,
    Link,
    Place,
    Spelled,
    Syntax,
    Written,
    arguments,
    behind_brackets,
    values_of,
    with_arguments,
)
from pipeline.languages.go_types import GO_BASIC_TYPES

if TYPE_CHECKING:
    from tree_sitter import Node as Tree

    from code_intel.models import Edge
    from code_intel.review.checks import Context
    from code_intel.review.judges import SideFiles
    from code_intel.review.sources import Snapshot
    from pipeline.languages.go_surface import Package, Surface


#: Gives what somebody has read, or will, of the packages before and after the same change: each is read once then.
ReadOfGo: TypeAlias = "Callable[[], tuple[Surface, Surface]]"


@dataclass
class GoUses:
    """What one review has read so far of the uses of Go names: a name may be used on every line of a file, and a constant a hundred times."""

    calls: dict[str, _Calls] = field(default_factory=dict)  # path -> the calls in the file as it is now
    called: dict[str, str] = field(default_factory=dict)  # path before the change -> the name of its package
    uses: dict[tuple[str, str, bool], dict[int, list[Tree]]] = field(default_factory=dict)  # (definition, path, sure) -> line -> see _names
    moved: dict[str, str] = field(default_factory=dict)  # path before the change -> path now, of the files that have another one
    ways: dict[tuple[str, str, str], tuple[set[str], set[str]]] = field(default_factory=dict)  # (folder, that now, the user's) -> see _ways


class _NoLinks:
    """The graph of a change that nobody built: what is asked of it is about methods."""

    def __init__(self) -> None:
        self.outgoing: dict[str, list[Edge]] = {}
        self.symbols: dict[str, Node] = {}

    def file_of(self, sid: str) -> str:
        return sid.split(":", 1)[0]


@dataclass
class TwoSides:
    """What the questions here need of a change where no review of it runs."""

    base: SideFiles | Snapshot
    head: SideFiles | Snapshot
    go_sides: tuple[Surface, Surface] | None = None
    go_uses: GoUses | None = None
    hix: _NoLinks = field(default_factory=_NoLinks)


class GoJudge:
    """:class:`~code_intel.review.judges.Judge` for Go."""

    def __init__(self, base: SideFiles | Snapshot, head: SideFiles | Snapshot, read: ReadOfGo | None = None) -> None:
        self._base, self._head, self._read = base, head, read
        self._told: set[tuple[str, str, str]] = set()  # folder, package and name of the values that are gone

    @cached_property
    def _change(self) -> TwoSides:
        return TwoSides(self._base, self._head, self._read() if self._read is not None else None)

    def settles(self, gone: Node) -> bool:
        """A name of a package. A method is known here by its name alone, and one of another type can have that; what a function declares inside is
        used in it alone."""
        return not {".", "#"} & set(_name(gone))

    def values_gone(self, path: str, home: str) -> Iterator[Node]:
        """Another file of the package can have the name now, for all builds or for some. One that is another value there is no less there. Each name of
        a package once, of the file that gives it no more. Only for such a name is the package read: that takes long where it is large."""
        given_no_more = self._given_no_more(path, home)
        if not given_no_more:
            return
        change, file = self._change, Node(f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}", "", NodeKind.FILE, path)
        kept(change).moved[path] = home
        before = sides(change)[0].seen_from(_folder(path), _called(change, file), path)
        now = _package(change, file, path)
        for name in given_no_more:
            builds = before.builds.get(name, {})
            here = [place.line for place in builds.values() if place.path == path]
            stays = name in now.values and builds.keys() <= now.builds[name].keys()
            if here and not stays and name not in now.unreadable and (_folder(path), before.name, name) not in self._told:
                self._told.add((_folder(path), before.name, name))
                yield Node(f"{path}:{name}:{NodeKind.VARIABLE}", name, NodeKind.VARIABLE, path, min(here))

    def _given_no_more(self, path: str, home: str) -> list[str]:
        """The constants and variables that the file alone gave its package and, by its own words, does not give it now in the same builds."""

        def read(at: str, source: bytes) -> tuple[tuple[str, str, str, bool], list[str]]:
            head, called, cgo = head_of(source.decode(errors="replace"))
            gives = values_of(source) if is_read(at) else []
            return (_folder(at), called, build_condition(at, head, cgo), at.endswith("_test.go")), gives

        (where, was), (where_now, now) = read(path, self._base.source(path)), read(home, self._head.source(home))
        stays = set(now) if where == where_now else set[str]()
        return [name for name in dict.fromkeys(was) if name not in stays]

    def lines(self, gone: Node, home: str, path: str) -> dict[int, str | None]:
        """A name belongs to its folder: which file of that has it now does not matter."""
        change, out = self._change, dict[int, str | None]()
        kept(change).moved[gone.file_path] = home
        for sure in (False, True):
            for line in _uses(change, gone, path, sure=sure):
                if (where := lost_to(change, gone, path, line, sure=sure, all_that_changed=False)) is not None:
                    out[line] = where if sure else None
        return dict(sorted(out.items()))


def kept(ctx: Context | TwoSides) -> GoUses:
    if ctx.go_uses is None:
        files = () if isinstance(ctx, TwoSides) else ctx.diff.files
        ctx.go_uses = GoUses(moved={fd.old_path: fd.new_path for fd in files if fd.old_path and fd.new_path and fd.old_path != fd.new_path})
    return ctx.go_uses


def _calls_in(ctx: Context | TwoSides, path: str) -> _Calls:
    calls = kept(ctx).calls
    if path not in calls:
        calls[path] = _Calls(ctx, path)
    return calls[path]


def _uses(ctx: Context | TwoSides, gone: Node, path: str, *, sure: bool = True) -> dict[int, list[Tree]]:
    """The names in a file that are bound to the definition, by their lines; without ``sure`` those of which nobody can say it, for the file
    may read another copy of the package."""
    uses, at = kept(ctx).uses, (gone.id, path, sure)
    if at not in uses:
        uses[at] = {}
        for name in _names(ctx, gone, path, sure):
            uses[at].setdefault(name.start_point[0] + 1, []).append(name)
    return uses[at]


def type_stays(ctx: Context | TwoSides, method: Node) -> bool:
    """Whether the package still has the name of the type of a Go method that is gone, whose definition may be gone as well."""
    of = _name(method).rpartition(".")[0]
    return bool(of) and any(meaning.kind == "type" for meaning in _package(ctx, method, method.file_path).means.get(of, {}).values())


def lost_to(
    ctx: Context | TwoSides, gone: Node, path: str, line: int, user: str = "", *, sure: bool = True, all_that_changed: bool = True
) -> str | None:
    """What a line lost with a Go definition that is gone from its place: None for nothing, "" for all of it, and in words where, if
    other builds still have it. ``user``: the function around the line, where it is known. ``sure``: see _uses. ``all_that_changed``: a function
    that is new, too, and does not take what the line gives it. Otherwise that is left to who tells of the new function (`pr/verdict.py`)."""
    name, (base, head) = _name(gone), sides(ctx)
    before, after = base.seen_from(_folder(gone.file_path), _called(ctx, gone), gone.file_path), _package(ctx, gone, path)
    had, has = base.meanings(before, name), head.meanings(after, name)
    uses = _without_other_types(ctx, gone, path, line, user) if sure else _uses(ctx, gone, path, sure=False).get(line, [])
    if not uses:  # the word is one of something else
        return None
    calls = _calls_in(ctx, path)
    if not has:
        # the language's own takes the place, as `min` since Go 1.21, where the call is one of that as well
        own = "." not in name and name in _built_in(head.oldest_go(after.at))
        return None if own and not any(calls.is_no_call_of_the_language(use, name) for use in uses) else ""
    if name in before.values and all(meaning.kind == "type" for _home, meaning in has.values()):
        if any(calls.asks_for_a_value(use, after) for use in uses):
            return ""  # a type is no value (Go spec, "Operands")
    # what it took and gave is read as its names mean now: who writes `Order` has the type that the alias stands for
    was = [head.spelled(after if home is before else head.at(home.at) or home, meaning) for home, meaning in had.values()]
    now = [head.spelled(home, meaning) for home, meaning in has.values()]
    known = [one for one in was if one is not None]
    # a method is known by its name alone here, so another type's may stand on the line as well: then all of them have to be refused
    every = all if "." in name else any
    # what cannot be worked out is not told: the compiler says it, and an error that is none costs whoever reads it
    release, refused = head.oldest_go(after.at), list[Taken | None]()
    for (i, j), where in replaced(tuple(had), tuple(has), calls.condition, release).items() if known else ():
        one, old = now[j], was[i] or known[0]
        if one is None or one == old or (one in known and was[i] is None):
            continue
        if not all_that_changed and one.kind == old.kind == "function" and one not in known:
            continue
        if every(calls.refuses(use, one, old) is True for use in uses):
            refused.append(where)
    if refused:
        return "" if len(refused) > 1 or refused[0] is None else where_taken(refused[0])
    taken = taken_away(tuple(had) or ("",), tuple(has), (calls.condition,), release)
    return where_taken(taken) if taken is not None else None


def _without_other_types(ctx: Context | TwoSides, method: Node, path: str, line: int, user: str) -> list[Tree]:
    """The uses of a method on a line of a function but for those on a value of another type, which the graph of the change knows for
    certain: each by its place, as a line can call both."""
    uses = _uses(ctx, method, path).get(line, [])
    if not user or "." not in _name(method):
        return uses
    others = [
        e
        for e in ctx.hix.outgoing.get(user, ())
        if e.confidence >= 0.7
        and line == (e.metadata or {}).get("call_line")
        and (called := ctx.hix.symbols.get(e.target_id)) is not None
        and called.name == method.name
        and (_name(called), _folder(called.file_path)) != (_name(method), _folder(method.file_path))  # as one that only the tests have now
    ]
    places = {at[1] if (at := (e.metadata or {}).get("call_at")) else None for e in others}
    if None in places and len(uses) == 1:  # a method that is taken as a value: the link knows its line alone
        return []
    return [use for use in uses if _calls_in(ctx, path).characters_before(use) not in places]


def _built_in(release: int) -> frozenset[str]:
    """The names that the language declares itself for a module with a `go 1.N` line."""
    from pipeline.languages.go import GO_BUILTINS  # not at the top: the plug-in imports much that a review of another language does without

    return frozenset(name for name in GO_BUILTINS | GO_BASIC_TYPES if _SINCE.get(name, 0) <= release)


_SINCE = {"any": 18, "comparable": 18, "min": 21, "max": 21, "clear": 21}  # go.dev/doc/go1.18 and go1.21, "Changes to the language"


@dataclass(frozen=True)
class NewSignature:
    """A Go function or method that stays where it is and takes or gives something else now."""

    now: Spelled
    was: Spelled | None  # None where there was nothing of it before
    written: tuple[str, str]  # as the files say it, before and after


def signature(ctx: Context | TwoSides, node: Node) -> NewSignature | None:
    """What those have to give who call a definition that was not there before."""
    head = sides(ctx)[1]
    has = head.meanings(head.seen_from(_folder(node.file_path), _called(ctx, node), node.file_path), _name(node)).get(
        _condition(ctx.head.lines(node.file_path), node.file_path)
    )
    now = head.spelled(*has) if has is not None else None
    return NewSignature(now, None, ("", _written(head, node))) if now is not None and now.kind == "function" else None


def new_signature(ctx: Context | TwoSides, before: Node, after: Node) -> NewSignature | None:
    """What changed for those who call a definition; None for nothing, as where a parameter has another name."""
    (base, head), name = sides(ctx), _name(after)
    old, own = base.seen_from(_folder(before.file_path), _called(ctx, before), before.file_path), _package(ctx, before, after.file_path)
    had = base.meanings(old, name).get(_condition(ctx.base.lines(before.file_path), before.file_path))
    has = head.meanings(own, name).get(_condition(ctx.head.lines(after.file_path), after.file_path))
    if had is None or has is None:
        return None
    was, now = head.spelled(own, had[1]), head.spelled(*has)
    if was is None or now is None or was.kind != "function" or now.kind != "function" or _can_be_one(head, was, now):
        return None
    return NewSignature(now, was, (_written(base, before), _written(head, after)))


def _can_be_one(side: Surface, was: Spelled, now: Spelled) -> bool:
    """Whether a function takes and gives what it did, as far as this machine knows."""
    pairs = (was.bounds, now.bounds), (was.takes, now.takes), (was.gives, now.gives)
    return all(len(some) == len(others) and all(map(side.can_be_one, some, others)) for some, others in pairs)


def refused(ctx: Context | TwoSides, change: NewSignature, function: Node, path: str, at: list[int]) -> bool:
    """Whether Go surely refuses the call whose name begins at a place (``call_at`` of its link), as it stands after the change."""
    return refuses(ctx, change, function, path, at) is True


def refuses(ctx: Context | TwoSides, change: NewSignature, function: Node, path: str, at: list[int]) -> bool | None:
    """The same, with None where the text does not say."""
    calls, (line, before) = _calls_in(ctx, path), at
    uses = [use for use in _uses(ctx, function, path).get(line, ()) if calls.characters_before(use) == before]
    said = [calls.refuses(use, change.now, change.was) for use in uses]
    return True if True in said else False if said and None not in said else None


def _written(side: Surface, function: Node) -> str:
    """What a function takes and gives, in the words of its file."""
    file = side.syntax(function.file_path)
    kinds = ("function_declaration", "method_declaration")
    decl = next(
        (d for d in file.root.named_children if d.type in kinds and d.start_point[0] < (function.start_line or 0) <= d.end_point[0] + 1),
        None,
    )
    if decl is None:
        return ""
    bounds, *rest = (
        " ".join(text(each, file.source).split()) if (each := decl.child_by_field_name(f)) is not None else ""
        for f in ("type_parameters", "parameters", "result")
    )
    return bounds + " ".join(filter(None, rest))


def _condition(lines: list[str], path: str) -> str:
    first, _package_name, cgo = head_of("\n".join(lines))
    return build_condition(path, first, cgo)


def _ways(ctx: Context | TwoSides, gone: Node, path: str) -> tuple[set[str], set[str]]:
    """The import paths by which a file reaches the package of the definition, before the change and after it: those that lead to these files, and
    those that may lead to another copy, as another module of the project reads the version that is published."""
    (base, head), was, now = sides(ctx), _folder(gone.file_path), _now(ctx, gone)
    user, at = head.module_around(_folder(path)), (was, now, _folder(path))
    if at in kept(ctx).ways:
        return kept(ctx).ways[at]
    surely, maybe = set[str](), set[str]()
    for side, folder in ((base, was), (head, was), (head, now)):
        if (module := side.module_around(folder)) is None:
            continue
        for name in (name for name, where in side.modules.items() if where == module):
            here = user is not None and head.reads_here(user, name, module)
            (surely if here else maybe).add("/".join(filter(None, (name, folder[len(module) :].strip("/")))))
    kept(ctx).ways[at] = surely, maybe - surely
    return kept(ctx).ways[at]


def _names(ctx: Context | TwoSides, gone: Node, path: str, sure: bool) -> Iterator[Tree]:
    """The names in a file that are bound to the definition: in its package the plain name, where no block declares it; elsewhere that
    behind the name of the package, or the plain one after a dot import; of a method each one behind a dot. See _uses for ``sure``."""
    if not is_read(path):
        return
    (base, head), (of, _, name) = sides(ctx), _name(gone).rpartition(".")
    file, folder, called = head.syntax(path), _now(ctx, gone), _called_now(ctx, gone)
    inside = _folder(path) == folder and head_of(file.source.decode(errors="replace"))[1] == called
    if not sure and (of or inside):
        return
    imported = set[str]()
    if not of and not inside:
        surely, maybe = _ways(ctx, gone, path)
        no_module = base.module_around(_folder(gone.file_path)) is None and head.module_around(folder) is None
        for alias, at in imports_of(file.root, file.source):
            # without a go.mod the path begins with the place of the project below `$GOPATH/src`, which nothing here says
            may = at in maybe or (no_module and "." in at.partition("/")[0] and f"/{at}".endswith(f"/{folder}" if folder else ""))
            if at in surely if sure else may and at not in surely:
                imported |= {alias} if alias else {called, _called(ctx, gone)}
    bare = (inside or "." in imported) and not of and not _is_anothers(ctx, gone, path, file, inside=inside)
    todo = [file.root]
    while todo:
        node = todo.pop()
        todo += node.named_children
        if node.named_child_count or text(node, file.source) != name:
            continue
        behind = _behind(node)
        if of:
            found = behind is not None
        elif behind is not None:
            found = behind.start_byte in file.bound and file.bound[behind.start_byte] is None and text(behind, file.source) in imported
        else:
            found = (
                bare
                and node.start_byte in file.bound
                and file.bound[node.start_byte] is None
                and not _is_declared_there(node)
                and not _calls_in(ctx, path).is_field(node)
            )
        if found:
            yield node


def _behind(name: Tree) -> Tree | None:
    """What stands before the dot of `x.Name`."""
    around = name.parent
    if around is None or around.type not in ("selector_expression", "qualified_type"):
        return None
    before = around.child_by_field_name("operand" if around.type == "selector_expression" else "package")
    return before if before is not None and before.start_byte != name.start_byte else None


def _is_declared_there(name: Tree) -> bool:
    """Whether a name stands for itself alone: the package's, a type's where that is declared, and a parameter's where the function has no body:
    `List(limit int)` in an interface, `func(limit int)`."""
    around = name.parent
    is_one = around is not None and around.type in ("parameter_declaration", "variadic_parameter_declaration", "type_spec", "type_alias")
    return name.type == "package_identifier" or (is_one and around is not None and name in around.children_by_field_name("name"))


def _is_anothers(ctx: Context | TwoSides, gone: Node, path: str, file: Syntax, *, inside: bool) -> bool:
    """Whether the bare name of the definition leads elsewhere in this file: an import has that name now, or brings it (`import . "shop/tax"`), or
    the file's own package declares it. No file could have both (Go spec, "Declarations and scope")."""
    head, name, home = sides(ctx)[1], _name(gone), _package(ctx, gone, path)
    for alias, at in imports_of(file.root, file.source):
        package = head.imported(at)
        if alias == ".":  # it brings what the package exports
            found = package is not None and package.at != home.at and name[:1].isupper() and name in package.means
        elif alias or (package is not None and package.name):
            found = name == (alias or (package.name if package is not None else ""))
        else:  # its own source says what it is called, and mostly it is a part of the path: `gopkg.in/yaml.v3`, `example.com/golang-lru/v2`
            found = name in re.split(r"[\W_]", "/".join(at.split("/")[-2:]))
        if found:
            return True
    called = head_of(file.source.decode(errors="replace"))[1]
    return not inside and name in head.seen_from(_folder(path), called, path).means


_INTERFACES = frozenset({"error", "any", "comparable"})
_COMPARED = ("==", "!=", "<", "<=", ">", ">=")
_FRACTIONS = frozenset({"float32", "float64", "complex64", "complex128"})
_BITS = {
    "int8": 8,
    "int16": 16,
    "int32": 32,
    "int64": 64,
    "int": 64,
    "uint8": 8,
    "uint16": 16,
    "uint32": 32,
    "uint64": 64,
    "uint": 64,
    "uintptr": 64,
}


@dataclass(frozen=True)
class _Constant:
    """A constant expression (Go spec, "Constants"). One without a type of its own takes the one that is asked for."""

    kind: str  # "int", "rune", "float", "imaginary", in this order; "text", "truth", "nil"
    value: Fraction | None = None  # of a number, where the text says it
    whole: bool = False  # of a number that is shifted: only a type of whole numbers will do ("Operators")
    typed: bool = False

    def fits(self, wanted: str) -> bool | None:
        """Whether a type of the language can have it (Go spec, "Representability"); None where its value is not known."""
        if self.kind in _DEFAULTS and (self.kind not in _NUMBERS or wanted in ("string", "bool")):
            return _DEFAULTS[self.kind] == wanted
        if wanted in _FRACTIONS:
            return not self.whole
        if self.value is None or wanted not in _BITS:
            return None
        low, high = _range(wanted)
        return self.value.denominator == 1 and low <= self.value < high


_NUMBERS = ("int", "rune", "float", "imaginary")
_DEFAULTS = {"int": "int", "rune": "int32", "float": "float64", "imaginary": "complex128", "text": "string", "truth": "bool"}


def _range(word: str) -> tuple[int, int]:
    return (0, 2 ** _BITS[word]) if word.startswith("u") else (-(2 ** (_BITS[word] - 1)), 2 ** (_BITS[word] - 1))


# how many values the functions of the language take (Go spec, "Built-in functions")
_TAKE = {
    **dict.fromkeys(("min", "max", "append"), (1, 1 << 30)),
    **dict.fromkeys(("clear", "len", "cap", "close", "panic", "new", "real", "imag"), (1, 1)),
    **dict.fromkeys(("copy", "delete", "complex"), (2, 2)),
    "make": (1, 3),
    "recover": (0, 0),
}


_Asking: TypeAlias = Asking[Spelled | None]  # what an expression gives, as a value; None where nothing is known of it
_Reckoning: TypeAlias = Asking[_Constant | None]
_TEXT: Written = ((BASIC, "string"),)
_LIST: Written = ((SIGN, "["), (SIGN, "]"))
_MOST_BITS = 4096  # Go's own compiler refuses a whole number of more than 512 ("constant multiplication overflow")


def _value(*kinds: Written) -> Spelled:
    """What gives values of these types."""
    return Spelled("value", gives=kinds)


def _only(found: Spelled | None) -> Written:
    """The type of what gives one value; () where it is not known."""
    return found.gives[0] if found is not None and found.kind == "value" and len(found.gives) == 1 else ()


@dataclass(frozen=True)
class _Call:
    """A call, with what it hands on and the type arguments that are written in it: `Price[int](x)`."""

    at: Tree
    given: list[Tree]
    types: list[Tree]


class _Calls:
    """The calls in a file, as far as its syntax says what they give and take."""

    def __init__(self, ctx: Context | TwoSides, path: str) -> None:
        head = sides(ctx)[1]
        self.ctx, self.path, self.head = ctx, path, head
        self.file: Syntax = head.syntax(path)
        first, called, cgo = head_of(self.file.source.decode(errors="replace"))
        self.condition = build_condition(path, first, cgo)
        self.own: Package = head.seen_from(_folder(path), called, path)
        self._types: dict[int, Spelled | None] = {}  # place of a name that is declared here -> what it gives
        self._constants: dict[int, _Constant | None] = {}  # place of a constant that is declared here -> its value
        self._places: dict[
            tuple[Package, str], tuple[_Calls, Tree | None]
        ] = {}  # where a name of a package is declared; a folder can hold two

    @cached_property
    def through_type(self) -> set[tuple[int, int]]:
        """Where the file calls a method through its type (Go spec, "Method expressions"), as the graph of the change knows it."""
        edges = (e for sid, some in self.ctx.hix.outgoing.items() if self.ctx.hix.file_of(sid) == self.path for e in some)
        return {(at[0], at[1]) for e in edges if (said := e.metadata or {}).get("through_type") and (at := said.get("call_at"))}

    @cached_property
    def imports(self) -> list[tuple[str, str]]:
        return imports_of(self.file.root, self.file.source)

    def characters_before(self, name: Tree) -> int:
        """How many characters stand before a name on its line."""
        return len(self.file.source[name.start_byte - name.start_point[1] : name.start_byte].decode("utf-8", errors="replace"))

    def is_no_call_of_the_language(self, use: Tree, name: str) -> bool:
        """Whether Go surely refuses a use of the name as the language's own function or type (Go spec, "Built-in functions")."""
        call = self._call(use)
        if name in GO_BASIC_TYPES or name not in _TAKE:
            return False
        if call is None or call.types:
            return True  # it is no value, and takes no type arguments
        given, (least, most) = call.given, _TAKE[name]
        if not least <= len(given) <= most:
            return True
        if _hands_on_a_list(given):  # `append(all, more...)` alone, which needs one to add to
            return name != "append" or len(given) != 2
        if name not in ("min", "max"):
            return False
        for each in given:  # numbers and texts have an order
            constant, kind = self._constant(each), self._underlying(self._type_of(each))
            if constant is not None and constant.kind in ("truth", "nil"):
                return True
            if kind and (kind[0][0] != BASIC or kind[0][1] in ("bool", "complex64", "complex128", *_INTERFACES)):
                return True
        return self._are_of_two_types(given)

    def _are_of_two_types(self, given: list[Tree]) -> bool:
        """Whether some of these values surely have another type than the rest (Go spec, "Min and max": as the operands of a sum)."""
        types = [kind for each in given if (kind := self._type_of(each))]
        constants = [(each, constant.kind == "text") for each in given if (constant := self._constant(each)) is not None]
        if not types:
            return len({is_text for _each_one, is_text in constants}) > 1
        named = {kind for kind in types if len(kind) == 1 and kind[0][0] in (BASIC, NAMED)}
        return len(named) > 1 or any(self._does_not_fit(each, (), types[0], ()) for each, _is_text in constants)

    def asks_for_a_value(self, use: Tree, home: Package) -> bool:
        """Whether only a value can stand where a name does that is a type of *home* now, and it is not called: `x + Limit`. The type itself is meant in
        `var m Limit`, in `(*Limit)(nil)` and before a method, `Limit.String` (Go spec, "Conversions", "Method expressions")."""
        around = _with_brackets(use)[0].parent
        if around is None or _is_surely_a_type(use) or self._call(use) is not None:
            return False
        if around.type == "selector_expression":
            member = f"{text(use, self.file.source)}.{text(part(around, 'field'), self.file.source)}"
            return all(meaning.kind != "function" for _home, meaning in self.head.meanings(home, member).values())
        return not (around.type == "unary_expression" and part(around, "operator").type == "*" and _is_in_parentheses(around))

    def is_field(self, name: Tree) -> bool:
        """Whether a name is the key of a field, `row{price: 1}`, and not one of a map or the place in a list. Where nobody here knows the type, it is one."""
        element = name.parent
        pair = element.parent if element is not None and element.type == "literal_element" else None
        if pair is None or pair.type != "keyed_element" or pair.named_children[0] != element:
            return False
        return self._underlying(self._type_of_literal(pair.parent))[:1] not in (((SIGN, "map"),), ((SIGN, "["),))

    def _made_of(self, kind: Tree) -> Written:
        """A type that is written in the file, as far as it is known: a map stays one where nobody here knows what it holds, and how long an array is
        does not matter."""
        if kind.type == "map_type":
            return ((SIGN, "map"), (SIGN, "["), *self._made_of(part(kind, "key")), (SIGN, "]"), *self._made_of(part(kind, "value")))
        if kind.type in ("array_type", "implicit_length_array_type", "slice_type"):
            return (*_LIST, *self._made_of(part(kind, "element")))
        if kind.type == "pointer_type":
            return ((SIGN, "*"), *self._made_of(kind.named_children[0]))
        return self._written(kind)

    def _type_of_literal(self, literal: Tree | None) -> Written:
        """The type of what stands in `{...}`: as it is written before that, or as the literal around it says (Go spec, "Composite literals")."""
        around = literal.parent if literal is not None else None
        if around is None or around.type not in ("composite_literal", "literal_element"):
            return ()
        if around.type == "composite_literal":
            return self._made_of(part(around, "type"))
        pair = around.parent
        is_pair = pair is not None and pair.type == "keyed_element"
        key, value = self._held(self._type_of_literal(pair.parent if is_pair and pair is not None else pair))
        kind = key if is_pair and pair is not None and pair.named_children[0] == around else value
        return kind[1:] if kind[:1] == ((SIGN, "*"),) else kind  # `[]*Row{{price: 1}}`

    def refuses(self, use: Tree, now: Spelled, was: Spelled | None = None) -> bool | None:
        """Whether Go refuses a use as it stands, with what the name is now; None where the text does not say. ``was``: what fitted so far."""
        call = self._call(use)
        if now.kind == "type":
            made = now.bounds[0] if now.bounds else ()
            return call is not None and (
                len(call.given) != 1
                or _hands_on_a_list(call.given)
                or (_lacks_an_argument(made) and not call.types)
                or self._cannot_become(call.given[0], self._with_types(made, call.types))
            )
        if _is_surely_a_type(use):
            return True
        if call is None or now.kind != "function":
            return call is not None
        is_taken = self._takes(call.at, len(now.gives))
        if len(call.types) > len(now.bounds) or is_taken is False:
            return True
        given, takes = call.given, tuple(self._with_types(each, call.types) for each in now.takes)
        old = was.takes if was is not None and was.kind == "function" else ()
        more, whole = _takes_more(takes), _hands_on_a_list(given)
        if whole:  # `f(all...)`: one list as it is, for `...T` alone (Go spec, "Passing arguments to ... parameters")
            if not more:
                return True
            given, takes, old, more = [*given[:-1], *_each(given[-1])], _with_a_list(takes), _with_a_list(old), False
        types = [self._type_of(each) for each in given]
        if len(given) == 1 and given[0].type == "call_expression" and not whole:  # `f(g())` hands on all that g gives
            if (gives := settled(self._results(given[0]))) is None:
                return None
            types = list(gives.gives)
        if (use.start_point[0] + 1, self.characters_before(use)) in self.through_type:  # `Cart.Bill(c, 1)`: the receiver comes first
            if not types:
                return True
            types, given = types[1:], given[1:]
        if len(types) < len(takes) - more or (len(types) > len(takes) and not more):
            return True
        said = [
            self._does_not_fit(given[i] if len(types) == len(given) else None, kind, _parameter(takes, i), _parameter(old, i))
            for i, kind in enumerate(types)
        ]
        return True if True in said else None if None in said or is_taken is None else False

    def _call(self, use: Tree) -> _Call | None:
        """The call whose function a name is: `Price(x)`, `shop.Price(x)`, `(Price)(x)`, `Price[int](x)`."""
        at, types = _with_brackets(use)
        call = at.parent
        if call is None or not all(self._is_type(each) for each in types):  # `prices[i](x)` calls what a list has there
            return None
        if types and call.type == "type_conversion_expression" and call.child_by_field_name("type") == at:
            return _Call(call, [part(call, "operand")], types)
        listed = call.child_by_field_name("arguments") if call.type == "call_expression" else None
        if listed is None or call.child_by_field_name("function") != at:
            return None
        behind = call.child_by_field_name("type_arguments")
        return _Call(call, _each(listed), types if behind is None else _each(behind))

    def _is_type(self, written: Tree) -> bool:
        """Whether what stands in brackets is a type."""
        while True:
            if written.type in ("type_elem", "pointer_type", "parenthesized_type", "parenthesized_expression"):
                written = written.named_children[0]
            elif written.type in ("unary_expression", "index_expression"):  # `*N`, `Cart[int]`
                written = part(written, "operand")
            else:
                break
        if written.type not in ("identifier", "type_identifier", "selector_expression", "qualified_type"):
            return written.type.endswith("_type")
        if (declared := self.file.bound.get(written.start_byte)) is not None:
            return declared.parent is not None and declared.parent.type in ("type_parameter_declaration", "type_spec", "type_alias")
        return bool(self._underlying(self._written(written)))

    def _with_types(self, kind: Written, types: list[Tree]) -> Written:
        """A type with the type arguments of a call for its parameters, as far as these are known: not those read as `*x` or `x[i]`."""
        read_as_values = ("unary_expression", "index_expression", "parenthesized_expression")
        return with_arguments(kind, [self._written(each) if each.type not in read_as_values else () for each in types]) if types else kind

    def _cannot_become(self, given: Tree, made: Written) -> bool:
        """Go spec, "Conversions": a number, a text or a truth becomes no struct, map, function, channel or pointer; one struct becomes another
        if both have the same fields."""
        made, constant = self._underlying(made), self._constant(given)
        if not made or (constant is not None and constant.kind == "nil"):
            return False
        kind = self._underlying(self._type_of(given)) if constant is None else ((BASIC, "int"),)
        if not kind or kind[0][1] in ("interface", *_INTERFACES):
            return False
        if (SIGN, "struct") in (kind[0], made[0]):
            kind, made = (tuple(word for word in some if word[1][:1] != '"') for some in (kind, made))  # the tags do not count
            return made[0][1] not in ("interface", *_INTERFACES) and self._are_identical(kind, made) is False
        return kind[0][0] == BASIC and made[0] in ((SIGN, "map"), (SIGN, "("), (SIGN, "chan"), (SIGN, "*"))

    def _underlying(self, kind: Written) -> Written:
        """What a type with a name is made of, one with type parameters by the arguments that stand for them (Go spec, "Underlying
        types", "Instantiations"). () for one that is not known, or not all of it."""
        for _ in range(20):
            if not kind or kind[0][0] != NAMED:
                return () if _lacks_an_argument(kind) else kind
            at, _dot, name = kind[0][1].rpartition(".")
            home = self.head.home(self.own, at)
            said = self._one(home, name) if home is not None else None
            if said is None or said.kind != "type" or not said.bounds:
                return ()
            kind = with_arguments(said.bounds[0], arguments(kind[1:])[0])
        return ()

    def _takes(self, call: Tree, results: int) -> bool | None:
        """Whether the place where a call stands may take that many results (Go spec, "Assignment statements", "Return statements"). None where
        another call is handed several: that one's parameters decide."""
        at = call
        while at.parent is not None and at.parent.type == "parenthesized_expression":
            at = at.parent
        around = at.parent
        if around is None or around.type in ("expression_statement", "go_statement", "defer_statement"):
            return True
        if around.type == "argument_list" and len(_each(around)) == 1:  # `print(f())` takes as many as there are
            return results > 0 if results < 2 else None
        if around.type != "expression_list" or len(_each(around)) > 1:
            if around.type in ("var_spec", "const_spec"):  # a grammar without a list around a single value
                return results == len(around.children_by_field_name("name"))
            return results == 1
        place = around.parent
        if place is None:
            return True
        if place.type == "return_statement":
            function = place.parent
            while function is not None and function.type not in ("function_declaration", "method_declaration", "func_literal"):
                function = function.parent
            result = function.child_by_field_name("result") if function is not None else None
            if result is None or result.type != "parameter_list":
                return results == (result is not None)
            return results == sum(max(1, len(each.children_by_field_name("name"))) for each in _each(result))
        if place.type in ("var_spec", "const_spec"):
            return results == len(place.children_by_field_name("name"))
        left = place.child_by_field_name("left")
        return left is None or left == around or results == (len(_each(left)) if left.type == "expression_list" else 1)

    def _does_not_fit(self, given: Tree | None, kind: Written, now: Written, was: Written) -> bool | None:
        """Go spec, "Assignability": a constant takes the type that is asked for, if that can have its value; a value has its own."""
        if not now or kind == now:
            return False
        if _is_open(now) or _is_open(kind):
            return None
        made, constant = self._underlying(now), self._constant(given) if given is not None else None
        is_interface = made[:1] == ((SIGN, "interface"),) or made in [((BASIC, word),) for word in _INTERFACES]
        if constant is not None:
            if constant.kind == "nil":
                return bool(made) and not is_interface and not _can_be_nil(made)
            if is_interface:
                return len(made) != 3  # only one that asks for nothing takes a number
            if not made:
                return None
            if made[0][0] != BASIC:
                return True
            fits = constant.fits(made[0][1])
            if fits is None and len(was) == 1 and was[0][1] in _BITS and made[0][1] in _BITS:
                (low, high), (least, most) = _range(made[0][1]), _range(was[0][1])
                fits = True if low <= least and most <= high else None  # whatever fitted before
            return None if fits is None else not fits
        own = self._underlying(kind)
        if is_interface:  # which other types have what an interface asks for is not told here
            if own[:1] == made[:1] == ((SIGN, "interface"),):
                return self._asks_for_more(made, own)
            return False if now == was or len(made) == 3 or made == ((BASIC, "any"),) else None
        if not kind and now == was:
            return False
        if not own or not made:
            return None
        if kind[0][0] in (BASIC, NAMED) and now[0][0] in (BASIC, NAMED):  # one with other arguments is another one, too
            # two types with a name are two types (Go spec, "Type identity")
            return None if self._are_identical(kind, now) is None else True
        if own[0] == (SIGN, "chan") and own[1:2] != ((SIGN, "<-"),) and _is_channel(made):  # to one that sends or receives alone as well
            own, made = own[1:], made[2 if (SIGN, "<-") in made[:2] else 1 :]
        same = self._are_identical(own, made)
        return None if same is None else not same

    def _are_identical(self, one: Written, other: Written) -> bool | None:
        """Go spec, "Type identity"; None where the words do not say it, as with an interface that is made of others,
        or where one is of a package whose source is not on this machine."""
        if one == other:
            return True
        is_unsaid = (SIGN, EMBEDDED) in (*one, *other) or _is_open(one) or _is_open(other)
        return None if is_unsaid or self.head.can_be_one(one, other) else False

    def _asks_for_more(self, interface: Written, given: Written) -> bool | None:
        """Whether an interface asks for a method that a value of another one does not surely have (Go spec, "Implementing an interface")."""
        (wanted, all_wanted), (has, all_had) = _methods(interface), _methods(given)
        same = [
            self._are_identical(has[name], signature) if name in has else None if not all_had else False
            for name, signature in wanted.items()
        ]
        return True if False in same else None if None in same or not all_wanted else False

    def _type_of(self, given: Tree) -> Written:
        """The type that an expression surely has now, as far as the text says it: the one that is written where its parts are declared.
        () for one that is not known, and for a constant without a type."""
        return _only(settled(self._kinds(given)))

    def _kinds(self, given: Tree) -> _Asking:
        """The same as the value that an expression gives."""
        while given.type == "parenthesized_expression":
            given = given.named_children[0]
        if given.type == "identifier":
            return (yield self._of_name(given))
        if given.type in ("composite_literal", "type_conversion_expression", "type_assertion_expression"):
            return _value(self._written(part(given, "type")))
        if given.type == "func_literal":
            return _value(self._written(given))
        if given.type == "call_expression":
            return (yield self._results(given))
        if given.type == "selector_expression":
            found = yield self._selected(given)
            return _value(_as_words(found)) if found is not None and found.kind == "function" else found
        if given.type == "unary_expression":
            kind, sign = _only((yield self._kinds(part(given, "operand")))), part(given, "operator").type
            if sign == "&":
                return _value(((SIGN, "*"), *kind)) if kind else None
            if sign == "*":
                return _value(kind[1:]) if kind[:1] == ((SIGN, "*"),) else None
            if sign == "<-":
                return _value(self._handed_on(kind)[0])
            return _value(kind) if sign in ("+", "-", "^", "!") else None
        if given.type == "index_expression":
            kind = _only((yield self._kinds(part(given, "operand"))))
            return _value(((BASIC, "uint8"),) if self._underlying(kind) == _TEXT else self._held(kind)[1])
        if given.type == "slice_expression":  # of an array it makes a list, of all others the same again
            kind = _only((yield self._kinds(part(given, "operand"))))
            made, (_key, held) = self._underlying(kind), self._held(kind)
            return _value(kind if made == _TEXT or made[:2] == _LIST else (*_LIST, *held) if held and made[:1] != ((SIGN, "map"),) else ())
        if given.type == "binary_expression" and (sign := part(given, "operator").type) not in _COMPARED:
            left = yield self._kinds(part(given, "left"))
            return left if _only(left) or sign in ("<<", ">>") else (yield self._kinds(part(given, "right")))
        return None

    def _held(self, kind: Written) -> tuple[Written, Written]:
        """The types of the key and of the value in a list, an array, one behind a pointer, or a map; () for any other."""
        made = self._underlying(kind)
        if made[:1] == ((SIGN, "*"),) and (made := self._underlying(made[1:]))[:2] in ((), _LIST, *(((SIGN, "map"), (SIGN, "[")),)):
            return (), ()
        at = 1 if made[:1] == ((SIGN, "map"),) else 0
        if made[at : at + 1] != ((SIGN, "["),):
            return (), ()
        end = behind_brackets(made, at)
        return (made[at + 1 : end - 1] if at else ((BASIC, "int"),)), made[end:]

    def _handed_on(self, kind: Written) -> tuple[Written, Written]:
        """The types that `range` gives for a value (Go spec, "For statements with range clause"); the first is what a channel gives."""
        made = self._underlying(kind)
        if made[:2] == ((SIGN, "<-"), (SIGN, "chan")):
            return made[2:], ()
        if made[:1] == ((SIGN, "chan"),):
            return (made[1:] if made[1:2] != ((SIGN, "<-"),) else ()), ()
        if made == _TEXT:
            return ((BASIC, "int"),), ((BASIC, "int32"),)
        return (kind, ()) if len(made) == 1 and made[0][1] in _BITS else self._held(kind)

    def _of_name(self, name: Tree) -> _Asking:
        there, declared = self._declared(name)
        if declared is None or declared.parent is None:
            return None
        if declared.parent.type == "function_declaration":
            return _value(there._written(declared.parent))
        if declared.start_byte not in there._types:
            there._types[declared.start_byte] = None  # what is set from itself, through others, does not compile
            there._types[declared.start_byte] = yield there._of_declaration(declared)
        return there._types[declared.start_byte]

    def _declared(self, name: Tree) -> tuple[_Calls, Tree | None]:
        """The name where it is declared, and the file of that: in a block around, or in the package, if it has one declaration there."""
        said, declared = text(name, self.file.source), self.file.bound.get(name.start_byte)
        if declared is not None:
            return self, declared
        return self._of_package(self.own, said)

    def _of_package(self, package: Package, said: str) -> tuple[_Calls, Tree | None]:
        if (package, said) not in self._places:
            self._places[package, said] = self._place_of(package, said)
        return self._places[package, said]

    def _place_of(self, package: Package, said: str) -> tuple[_Calls, Tree | None]:
        if (place := package.names.get(said)) is None or not place.line or len(package.builds.get(said, {})) != 1:
            return self, None
        there = _calls_in(self.ctx, place.path)
        todo = [each for each in there.file.root.named_children if each.start_point[0] < place.line <= each.end_point[0] + 1]
        while todo:
            at = todo.pop()
            if at.type == "identifier" and at.start_point[0] + 1 == place.line and text(at, there.file.source) == said:
                if at.parent is not None and at.parent.type in ("var_spec", "const_spec", "function_declaration"):
                    return there, at
            todo += [each for each in at.named_children if each.type != "block"]
        return self, None

    def _of_declaration(self, name: Tree) -> _Asking:
        """The type of a parameter or a variable, by the node that declares it."""
        spec = name.parent
        if spec is not None and spec.type == "expression_list":  # `a, b := f()`
            names, spec = _each(spec), spec.parent
            if spec is not None and spec.type == "range_clause":
                over, i = part(spec, "right"), names.index(name)
                kind = _only((yield self._kinds(over))) or self._default(over)
                return _value(self._handed_on(kind)[i])
            values = (
                _each(right)
                if spec is not None and spec.type == "short_var_declaration" and (right := spec.child_by_field_name("right")) is not None
                else []
            )
        elif spec is not None and spec.type in ("parameter_declaration", "variadic_parameter_declaration", "var_spec", "const_spec"):
            if (written := spec.child_by_field_name("type")) is not None:
                more = ((SIGN, "["), (SIGN, "]")) if spec.type == "variadic_parameter_declaration" else ()
                kind = self._written(written)
                return _value((*more, *kind)) if kind else None
            names, value = spec.children_by_field_name("name"), spec.child_by_field_name("value")
            values = [] if value is None or spec.type == "const_spec" else _each(value) if value.type == "expression_list" else [value]
        else:
            return None
        i = next((i for i, each in enumerate(names) if each == name), None)
        if i is None or not values:
            return None
        if len(values) == len(names):
            return _value(_only((yield self._kinds(values[i]))) or self._default(values[i]))
        if len(values) == 1 and len(names) == 2 and values[0].type in ("index_expression", "unary_expression", "type_assertion_expression"):
            return (yield self._kinds(values[0])) if i == 0 else _value(((BASIC, "bool"),))  # `x, ok := m[key]`
        found = (yield self._results(values[0])) if len(values) == 1 and values[0].type == "call_expression" else None
        return _value(found.gives[i]) if found is not None and len(found.gives) == len(names) else None

    def _default(self, given: Tree) -> Written:
        """The type that a variable gets from a constant without one (Go spec, "Constants")."""
        constant = self._constant(given)
        return ((BASIC, _DEFAULTS[constant.kind]),) if constant is not None and constant.kind in _DEFAULTS else ()

    def _results(self, call: Tree) -> _Asking:
        """What a call gives now, each () where its type is not known; None where not even the number is."""
        function, listed = part(call, "function"), call.child_by_field_name("arguments")
        while function.type == "parenthesized_expression":
            function = function.named_children[0]
        if listed is None:
            return None
        said, given = text(function, self.file.source), _each(listed)
        if function.type == "identifier" and self.file.bound.get(function.start_byte) is None:
            if self._is_built_in(function):
                if said in ("len", "cap", "copy"):
                    return _value(((BASIC, "int"),))
                if said in ("new", "make") and given:
                    kind = self._written(given[0])
                    return _value(((SIGN, "*"), *kind) if said == "new" and kind else kind)
                if said in GO_BASIC_TYPES:
                    return _value(self._written(function))
                if said not in ("append", "min", "max") or not given:
                    return None
                for each in given[: 1 if said == "append" else None]:
                    if kind := _only((yield self._kinds(each))):
                        return _value(kind)
                return _value(())
            found = self._one(self.own, said)
        elif function.type == "selector_expression":
            found = yield self._selected(function)
        else:
            return _value(self._written(function)) if function.type.endswith("_type") else None
        if found is None or found.kind == "value":
            return None
        if found.kind == "type":
            return _value(self._written(function))
        return _value(*(() if _is_open(each) else each for each in found.gives))

    def _one(self, package: Package, name: str) -> Spelled | None:
        """What a name is now, if it is that in every build."""
        said = {self.head.spelled(home, meaning) for home, meaning in self.head.meanings(package, name).values()}
        return next(iter(said)) if len(said) == 1 else None

    def _selected(self, given: Tree) -> _Asking:
        """What stands behind the dot of `x.Name`: the type of a field, or a function or another name with what it is."""
        before, name = part(given, "operand"), text(part(given, "field"), self.file.source)
        if (package := self._package_before(given)) is not None:
            found = self._one(package, name)
            return found if found is not None and found.kind != "value" else None
        kind = _only((yield self._kinds(before)))
        how, word = kind[-1] if kind and all(one == (SIGN, "*") for one in kind[:-1]) else ("", "")
        at, _dot, of = word.rpartition(".")
        home = self.head.home(self.own, at) if how == NAMED else None
        if home is None:
            return None
        said_now = self._one(home, f"{of}.{name}")
        if said_now is not None and said_now.kind == "function":
            return said_now
        member = self.head.members(home, of).found.get(name)
        if member is None or not member.place.line or len(home.builds.get(f"{of}.{name}", {"": 0})) != 1:
            return None
        there = _calls_in(self.ctx, member.place.path)
        todo = [there.file.root]
        while todo:
            at_ = todo.pop()
            if at_.type == "field_declaration" and any(
                each.start_point[0] + 1 == member.place.line and text(each, there.file.source) == name
                for each in at_.children_by_field_name("name")
            ):
                return _value(there._written(part(at_, "type")))
            if at_.start_point[0] < member.place.line <= at_.end_point[0] + 1:
                todo += at_.named_children
        return None

    def _written(self, kind: Tree) -> Written:
        """A type that is written in the file; () for one with a name that a block or a type parameter has, or with a length that is not a number."""
        todo = [kind]
        if kind.type in ("function_declaration", "func_literal"):
            todo = [each for f in ("type_parameters", "parameters", "result") if (each := kind.child_by_field_name(f)) is not None]
            if kind.child_by_field_name("type_parameters") is not None:
                return ()
        while todo:
            at = todo.pop()
            if at.type in ("type_identifier", "identifier") and self.file.bound.get(at.start_byte) is not None and at.parent is not None:
                if at.type == "type_identifier" or at == kind:
                    return ()
            if (at.type == "array_type" and part(at, "length").type != "int_literal") or at.type == "implicit_length_array_type":
                return ()
            todo += at.named_children
        if kind.type == "identifier":  # a conversion, `Cents(x)`: the grammar does not know it for a type
            return self.head.written(self.own, (Link(STANDS_FOR, "", text(kind, self.file.source), (), Place("", 0, 0)),))
        return self.head.written(self.own, self.file.words(kind))

    def _constant(self, given: Tree) -> _Constant | None:
        """What an expression is that surely has no type of its own; None for any other."""
        found = settled(self._reckon(given))
        return found if found is not None and not found.typed else None

    def _reckon(self, given: Tree, iota: int | None = None) -> _Reckoning:
        """The constant that an expression is; None for one that is none, or is not known to be one. ``iota``: in which line of its group it stands."""
        while given.type == "parenthesized_expression":
            given = given.named_children[0]
        of = partial(self._reckon, iota=iota)
        if given.type in ("interpreted_string_literal", "raw_string_literal", "true", "false", "nil"):
            return _Constant({"true": "truth", "false": "truth", "nil": "nil"}.get(given.type, "text"))
        if given.type in ("int_literal", "float_literal", "rune_literal", "imaginary_literal"):
            return _Constant(given.type.removesuffix("_literal"), _number(given.type, text(given, self.file.source)))
        if given.type == "iota":
            return _Constant("int", Fraction(iota)) if iota is not None else None
        if given.type == "identifier":
            there, declared = self._declared(given)
            return (yield there._of_const(declared)) if declared is not None else None
        if given.type == "selector_expression":
            package = self._package_before(given)
            there, declared = (
                self._of_package(package, text(part(given, "field"), self.file.source)) if package is not None else (self, None)
            )
            return (yield there._of_const(declared)) if declared is not None else None
        if given.type == "call_expression":
            called, listed = part(given, "function"), given.child_by_field_name("arguments")
            name = text(called, self.file.source)
            if called.type != "identifier" or name not in ("min", "max") or listed is None or not self._is_built_in(called):
                return None
            each = []
            for one in _each(listed):
                each.append((yield of(one)))
            all_ = [one for one in each if one is not None]
            if not all_ or len(all_) < len(each) or any(one.kind not in _NUMBERS for one in all_):
                return None
            values = [one.value for one in all_ if one.value is not None]
            value = (min if name == "min" else max)(values) if len(values) == len(all_) else None
            return _Constant(max((one.kind for one in all_), key=_NUMBERS.index), value, typed=any(one.typed for one in all_))
        operator = given.child_by_field_name("operator")
        sign = operator.type if operator is not None else ""
        if given.type == "unary_expression" and sign in ("+", "-", "^", "!"):
            one = yield of(part(given, "operand"))
            if one is None or one.kind not in _NUMBERS or one.value is None:
                return one
            return replace(one, value={"+": one.value, "-": -one.value, "^": -one.value - 1}.get(sign))
        if given.type != "binary_expression":
            return None
        if sign in _COMPARED:  # of any two values (Go spec, "Comparison operators": "an untyped boolean value")
            return _Constant("truth")
        left = yield of(part(given, "left"))
        right = yield of(part(given, "right"))
        if left is None or (right is None and sign not in ("<<", ">>")):
            return None
        if sign in ("<<", ">>"):  # the type of what is shifted decides, whatever it is shifted by
            by = right.value if right is not None else None
            value = (
                _reckoned(sign, left.value, by)
                if left.value is not None and by is not None and by.denominator == 1 and 0 <= by < 512
                else None
            )
            return _Constant("int", value, whole=right is None or left.whole, typed=left.typed)
        if right is None or left.kind not in _NUMBERS or right.kind not in _NUMBERS:
            return left if right is not None and left.kind == right.kind else None
        kind = max(left.kind, right.kind, key=_NUMBERS.index)
        value = _reckoned(sign, left.value, right.value, kind) if left.value is not None and right.value is not None else None
        return _Constant(kind, value, left.whole or right.whole, left.typed or right.typed)

    def _of_const(self, name: Tree) -> _Reckoning:
        if name.start_byte not in self._constants:
            self._constants[name.start_byte] = None  # one that is set from itself does not compile
            self._constants[name.start_byte] = yield self._declares(name)
        return self._constants[name.start_byte]

    def _declares(self, name: Tree) -> _Reckoning:
        """The value of a constant, by the node that declares it. A line of a group without one repeats that above it (Go spec, "Iota")."""
        spec = name.parent
        if spec is None or spec.type != "const_spec" or spec.parent is None:
            return None
        group = [each for each in spec.parent.named_children if each.type == "const_spec"]
        at, i = group.index(spec), spec.children_by_field_name("name").index(name)
        says = next((each for each in reversed(group[: at + 1]) if each.child_by_field_name("value") is not None), None)
        values = _each(part(says, "value")) if says is not None else []
        if i >= len(values) or says is None:
            return None
        found = yield self._reckon(values[i], at)
        return replace(found, typed=True) if found is not None and says.child_by_field_name("type") is not None else found

    def _package_before(self, selector: Tree) -> Package | None:
        """The package of `prices.Limit`; None for a value before the dot."""
        before = part(selector, "operand")
        if before.type != "identifier" or before.start_byte not in self.file.bound or self.file.bound[before.start_byte] is not None:
            return None
        said = text(before, self.file.source)
        for alias, path in self.imports:
            package = self.head.imported(path) if alias in (said, None, "") else None
            if package is not None and said == (alias or package.name):
                return package
        return None

    def _is_built_in(self, name: Tree) -> bool:
        return self.file.bound.get(name.start_byte) is None and text(name, self.file.source) not in self.own.names


def _number(kind: str, said: str) -> Fraction | None:
    """The value of a literal (Go spec, "Integer literals", "Floating-point literals", "Rune literals"); None where Python reads it otherwise."""
    said = said.replace("_", "").lower() if kind != "rune_literal" else said
    try:
        if kind == "int_literal":
            return Fraction(int(said, 8) if said.isdigit() and said[0] == "0" else int(said, 0))
        if kind == "float_literal":
            return Fraction(float.fromhex(said)) if said.startswith("0x") else Fraction(said)
        return Fraction(ord(said[1:-1])) if kind == "rune_literal" and len(said) == 3 else None
    except ValueError:
        return None


def _reckoned(sign: str, left: Fraction, right: Fraction, kind: str = "int") -> Fraction | None:
    """The exact value of an operation on two constants (Go spec, "Constant expressions"); None where it is not told here."""
    if sign in ("+", "-", "*"):
        found = {"+": left + right, "-": left - right, "*": left * right}[sign]
        return found if max(found.numerator.bit_length(), found.denominator.bit_length()) <= _MOST_BITS else None
    if sign in ("/", "%") and right == 0:
        return None
    if sign == "/" and kind not in ("int", "rune"):
        return left / right
    if not left.denominator == right.denominator == 1:
        return None
    a, b = int(left), int(right)
    if sign in ("/", "%"):  # towards zero
        quotient = abs(a) // abs(b) * (1 if (a < 0) == (b < 0) else -1)
        return Fraction(quotient if sign == "/" else a - b * quotient)
    done = {"&": a & b, "|": a | b, "^": a ^ b, "&^": a & ~b}.get(sign)
    if done is None:
        done = a << b if sign == "<<" else a >> b if sign == ">>" else None
    return Fraction(done) if done is not None else None


def _with_brackets(use: Tree) -> tuple[Tree, list[Tree]]:
    """A name with what stands before its dot, the parentheses around it and the types in the brackets behind it, and those types."""
    at, types = use.parent or use if _behind(use) is not None else use, []
    while (around := at.parent) is not None:
        if around.type == "generic_type":
            types = _each(part(around, "type_arguments"))
        elif around.type == "index_expression" and around.child_by_field_name("operand") == at:
            types = [part(around, "index")]
        elif around.type not in ("parenthesized_expression", "parenthesized_type"):
            break
        at = around
    return at, types


def _is_in_parentheses(given: Tree) -> bool:
    return given.parent is not None and given.parent.type == "parenthesized_expression"


def _is_surely_a_type(use: Tree) -> bool:
    """Whether only a type can stand where a name does. The grammar also reads `f[int](x)` as a conversion, and `f[int, string]` as a type."""
    at, types = _with_brackets(use)
    around = at.parent.type if at.parent is not None else ""
    return (
        use.type == "type_identifier"
        and around != "type_instantiation_expression"
        and not (types and around == "type_conversion_expression")
    )


def _each(listed: Tree) -> list[Tree]:
    return [each for each in listed.named_children if each.type != "comment"]


def _as_words(function: Spelled) -> Written:
    """The type of a function used as a value, as one that is written out."""
    return tuple(
        word
        for some in (function.bounds, function.takes, function.gives)
        for one in (((SIGN, "("),), *some, ((SIGN, ")"),))
        for word in one
    )


def _is_channel(kind: Written) -> bool:
    return (SIGN, "chan") in kind[:1] or kind[:2] == ((SIGN, "<-"), (SIGN, "chan"))


def _is_open(kind: Written) -> bool:
    """Whether a type parameter is part of it (Go spec, "Type parameter declarations"), for which another type stands at every call, or a
    length that is not read here."""
    return any(how == SIGN and word[:1] == "$" for how, word in kind)


def _lacks_an_argument(kind: Written) -> bool:
    """Whether a type parameter is part of it. A length that has a name, `$ size`, leaves the kind of the type known."""
    return any(how == SIGN and word[:1] == "$" and word[1:].isdigit() for how, word in kind)


def _methods(asks: Written) -> tuple[dict[str, Written], bool]:
    """The methods that an interface names, each with what it takes and gives, and whether these are all."""
    found, i = {}, 2
    while i < len(asks) and asks[i] not in ((SIGN, EMBEDDED), (SIGN, "}")):
        end = behind_brackets(asks, behind_brackets(asks, behind_brackets(asks, i + 1)))
        found[asks[i][1]] = asks[i + 1 : end]
        i = end
    return found, asks[i:] == ((SIGN, "}"),)


def _hands_on_a_list(given: list[Tree]) -> bool:
    return bool(given) and given[-1].type == "variadic_argument"


def _takes_more(takes: tuple[Written, ...]) -> bool:
    return bool(takes) and takes[-1][0] == (SIGN, "...")


def _with_a_list(takes: tuple[Written, ...]) -> tuple[Written, ...]:
    """The parameters as a call sees them that hands on a whole list: `...T` is `[]T`."""
    return (*takes[:-1], (*_LIST, *takes[-1][1:])) if _takes_more(takes) else takes


def _parameter(takes: tuple[Written, ...], i: int) -> Written:
    """The type that the value at a place is asked to have; () for none."""
    more = _takes_more(takes)
    if i < len(takes) - more:
        return takes[i]
    return takes[-1][1:] if more else ()


def _can_be_nil(kind: Written) -> bool:
    """Go spec, "The zero value": pointers, functions, slices, channels and maps."""
    how, word = kind[0]
    return how == SIGN and (word in ("*", "(", "map", "chan", "<-") or (word == "[" and kind[1] == (SIGN, "]")))


def _package(ctx: Context | TwoSides, gone: Node, path: str) -> Package:
    """The package that the definition stood in, as a file sees it after the change."""
    return sides(ctx)[1].seen_from(_now(ctx, gone), _called_now(ctx, gone), path)


def _now(ctx: Context | TwoSides, gone: Node) -> str:
    """The folder that the package of the definition has now: another one if all its files moved."""
    was = _folder(gone.file_path)
    return was if was in sides(ctx)[1].folders else _folder(kept(ctx).moved.get(gone.file_path, gone.file_path))


def _called_now(ctx: Context | TwoSides, gone: Node) -> str:
    """The name of that package now."""
    (base, head), called = sides(ctx), _called(ctx, gone)
    if base.package(_folder(gone.file_path)).name != called:  # a program, or tests from outside
        return called
    return head.package(_now(ctx, gone)).name or called


def _called(ctx: Context | TwoSides, gone: Node) -> str:
    """The name of the package that the definition stood in: `main` for a program. Of a file that was not there before, what it says now."""
    called, path = kept(ctx).called, gone.file_path
    if path not in called:
        called[path] = head_of("\n".join(ctx.base.lines(path) or ctx.head.lines(path)))[1]
    return called[path]


def _name(node: Node) -> str:
    return node.id.rsplit(":", 2)[1]


def _folder(path: str) -> str:
    return path.rpartition("/")[0]
