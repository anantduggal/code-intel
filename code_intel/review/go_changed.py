"""What a released Go name is now, where it stays and is something else: a function that takes or gives other types, a field or a variable of
another type, a type that is made of something else, an interface that asks for more methods.

The rules are those of Go's own tool for this, golang.org/x/exp/apidiff (README.md there, "Definition of Compatibility"). It asks whether any code
could stop compiling. A reader wants to know more: whether the ordinary use does, a call as it stands, or only one that takes the
function for a value (:attr:`Change.breaks_use`).
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, replace

from pipeline.languages.go_surface import (
    BASIC,
    EMBEDDED,
    NAMED,
    SIGN,
    STANDS_FOR,
    Link,
    Meaning,
    Member,
    Package,
    Place,
    Spelled,
    Surface,
    Written,
    behind_brackets,
    stand_for,
    with_arguments,
)

ANY: Written = ((SIGN, "interface"), (SIGN, "{"), (SIGN, "}"))
#: What a type may be changed to without a loss: more bits of the same kind (``compatibleBasics`` in apidiff/compatibility.go).
_ROWS = (
    ("uint8", "uint16", "uint32", "uint", "uint64"),
    ("int8", "int16", "int32", "int", "int64"),
    ("float32", "float64"),
    ("complex64", "complex128"),
)
_WIDER = {(small, wide) for row in _ROWS for i, small in enumerate(row) for wide in row[i + 1 :]}


@dataclass(frozen=True)
class Change:
    says: str  # `takes other arguments`
    breaks_use: bool  # False: only of a function that is used as a value, or of a value that is handed on
    still: str = "A call as it stands still compiles; code outside this repository that takes it for a value of its old type does not."


#: Go spec, "Assignability": of two types that are made of the same, a value of one is one of the other unless both have a name.
_BY_NAME = (
    "A value whose type is written out, and one whose type has this very name, fits as before; one of a type with another name does not."
)


_GENERIC = "A call as it stands still compiles; code outside this repository that takes it for a value without saying its type does not."
_DEPENDS = "Whether a call as it stands still compiles depends on the types that it hands over."


_MORE = ((SIGN, "..."),)
#: The types that `nil` is a value of, by their first word; a slice is one too, an array is not.
_NIL = tuple(((SIGN, word),) for word in ("*", "map", "chan", "<-", "(", "interface"))
#: What Go takes a constant for that stands where nothing else says the type (Go spec, "Constants"), by how it is written.
_NUMBERS = {"1": "int", "'a'": "int32", "1.0": "float64", "1 + 0i": "complex128"}
_OTHERS = {"string": '""', "bool": "true"}
#: The numbers that are written for a type as a rule: `byte` and `rune` are the names of two of them for letters. Each type of numbers takes the
#: other ones as well, where the value fits into it (Go spec, "Representability"): `Count(1.0)` for an int.
_AS_A_RULE = {
    **dict.fromkeys("int int8 int16 int64 uint uint16 uint32 uint64 uintptr".split(), ("1",)),
    **dict.fromkeys(("uint8", "int32"), ("1", "'a'")),
    **dict.fromkeys(("float32", "float64"), ("1", "1.0")),
    **dict.fromkeys(("complex64", "complex128"), ("1", "1.0", "1 + 0i")),
}


@dataclass(frozen=True)
class _Argument:
    type_: Written | None  # None: it says none
    is_constant: bool = False
    unusual: str = ""  # how a constant is written that is one of another kind of number than the type


def _of_each(words: Written) -> Written:
    """The type of one argument where a function takes any number of them."""
    return words[1:] if words[:1] == _MORE else words


def _terms(bound: Written) -> list[Written]:
    """The types that a constraint lists, `~int | string`, also in an interface that has nothing else; none where it is no such list."""
    if bound[:3] == ((SIGN, "interface"), (SIGN, "{"), (SIGN, EMBEDDED)) and bound[-1:] == ((SIGN, "}"),):
        bound = bound[3:-1]
    if not bound or any(how != BASIC and (how, word) not in ((SIGN, "~"), (SIGN, "|")) for how, word in bound) or (SIGN, "|") not in bound:
        return []
    out: list[Written] = [()]
    for word in bound:
        out = [*out, ()] if word == (SIGN, "|") else [*out[:-1], (*out[-1], word)]
    return out


def _parameters_in(words: Written) -> bool:
    return any(how == SIGN and word[:1] == "$" and word[1:].isdigit() for how, word in words)


class Compared:
    """The same names on two sides: what others were given, and what they find now."""

    def __init__(self, before: Surface, after: Surface) -> None:
        self.before, self.after = before, after

    def changes(self, folder: str, name: str) -> Iterator[tuple[Change, dict[str, None]]]:
        """What is another one of a name of a package, or of a member `Order.Total`: each with the builds that have it."""
        had, has = (side.meanings(side.package(folder), name) for side in (self.before, self.after))
        if len(had) == len(has) == 1:
            pairs = [(next(iter(had)), next(iter(had.values())), next(iter(has.values())))]
        else:
            pairs = [(condition, had[condition], has[condition]) for condition in had if condition in has]
        found: dict[Change, dict[str, None]] = {}
        for condition, was, now in pairs:
            if (change := self._change(was, now)) is not None:
                found.setdefault(change, {})[condition] = None
        yield from found.items()

    def only(self, folder: str, name: str, builds: dict[str, None]) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """The builds with a change and those without."""
        both = self.before.package(folder).builds.get(name, {}).keys() & self.after.package(folder).builds.get(name, {}).keys()
        return tuple(builds), tuple(sorted(both - builds.keys()))

    def _change(self, was: tuple[Package, Meaning], now: tuple[Package, Meaning]) -> Change | None:
        (home, old), (at, new) = was, now
        if old.kind == new.kind == "type":
            return self._of_type(home, old, at, new)
        a, b = self.before.spelled(home, old), self.after.spelled(at, new)
        if a is not None and b is not None and a.kind == b.kind == "function":
            return self._of_function(a, b)
        kinds = _kind(a, old), _kind(b, new)
        if "" in kinds or {"function", "a named type"} <= {*kinds}:  # which may be one of a function
            return None
        if kinds[0] != kinds[1] and {"function", "type"} & {*kinds}:
            return Change(f"is {_KINDS[kinds[1]]} now, and was {_KINDS[kinds[0]]}", True)
        if (kinds[0] == "constant") != (kinds[1] == "constant"):
            return Change(
                "has a type of its own now" if kinds[0] == "constant" else "has no type of its own any more", kinds[0] == "constant"
            )
        written = self._today(self.before.written(home, old.typed)), self.after.written(at, new.typed)
        if not all(written) or self._same(*written):
            return None
        if (SIGN, "struct") in written[0] and self._around_a_struct(written[0]) == self._around_a_struct(written[1]):
            return None  # nobody could name that type: its fields are looked at one by one, as those of a type that is declared
        return self._under_a_name("has", *written) or Change("has another type", True)

    def _around_a_struct(self, words: Written) -> Written:
        """A type with one sign for the struct that it holds, written out or under a name, and for a pointer to that: its fields are read
        in the same way."""
        for i, (how, word) in enumerate(words):
            if (how, word) == (SIGN, "struct") or (how == NAMED and self._made(((how, word),))[:1] == ((SIGN, "struct"),)):
                end = behind_brackets(words, i + 1) if how == SIGN else i + 1
                return (*(words[: i - 1] if i and words[i - 1] == (SIGN, "*") else words[:i]), (SIGN, "struct"), *words[end:])
        return words

    def _under_a_name(self, does: str, old: Written, new: Written) -> Change | None:
        """The change of a type that is written out into one with a name that is made of the same, or the other way round, if it is that."""
        named, plain = (new, old) if len(new) == 1 and new[0][0] == NAMED else (old, new)
        if len(named) != 1 or named[0][0] != NAMED or not plain or plain[0][0] != SIGN:
            return None
        at, _, name = named[0][1].rpartition(".")
        package = self.after.at(at)
        if package is None or not (made := self._made(named)) or not self._same(plain, made):
            return None
        if named is new:
            return Change(f"{does} the same type under a name", False, _BY_NAME)
        if does == "takes":
            return Change("takes a wider type", False)
        lost = [
            m
            for m in self.after.members(package, name).found
            for _at, meaning in self._means(package, name, m)
            if meaning.kind == "function"
        ]
        return None if lost else Change(f"{does} the same type without its name", False, _BY_NAME)

    def _means(self, package: Package, name: str, member: str) -> Iterable[tuple[Package, Meaning]]:
        return self.after.meanings(package, f"{name}.{member}").values()

    def _today(self, words: Written) -> Written:
        """A type of before, as what its names mean now: one that moved and left an alias is the same to others."""
        out: list[tuple[str, str]] = []
        for word in words:
            at, _, name = word[1].rpartition(".")
            package = self.after.at(at) if word[0] == NAMED else None
            if package is not None and name in package.names:
                out += self.after.written(package, [Link(STANDS_FOR, "", name, (), Place("", 0, 0))])
            else:
                out.append(word)
        return tuple(out)

    def same(self, old: Written, new: Written) -> bool:
        """Whether a type of before is one with a type of now, by what its names mean now: also to who uses it in its own package, and sees what a
        type without export is made of."""
        return self._today(old) == new

    def _same(self, old: Written, new: Written) -> bool:
        """Whether two types are one to others, or can be. A type without export has another name now where the old one is gone: nobody could write it."""

        def alike(a: tuple[str, str], b: tuple[str, str]) -> bool:
            (folder, _, name), (at, _, called) = a[1].rpartition("."), b[1].rpartition(".")
            return self.after.can_be_one((a,), (b,)) or (
                a[0] == b[0] == NAMED
                and folder == at
                and folder in self.after.folders
                and not name[:1].isupper()
                and not called[:1].isupper()
                and name not in self.after.package(folder).names
                and called not in self.before.package(folder).names
            )

        old, new = _comparable(old, new)
        return len(old) == len(new) and all(map(alike, old, new))

    def _all_same(self, old: tuple[Written, ...], new: tuple[Written, ...]) -> bool:
        return len(old) == len(new) and all(map(self._same, old, new))

    def _of_function(self, old: Spelled, new: Spelled) -> Change | None:
        bounds, takes, gives = (tuple(map(self._today, some)) for some in (old.bounds, old.takes, old.gives))
        if new.bounds and not bounds:
            return self._of_generic(takes, gives, new)
        if len(bounds) != len(new.bounds):
            return Change("has other type parameters", True)
        said: list[Change] = []
        if not self._all_same(takes, new.takes):
            more = new.takes[len(takes) :]
            if self._all_same(takes, new.takes[: len(takes)]) and len(more) == 1 and more[0][0] == (SIGN, "..."):
                said.append(Change("takes more arguments, which a call may leave out", False))
            elif len(takes) == len(new.takes):
                each = [
                    Change("takes a wider type", False)
                    if b == ((SIGN, "..."), *a) or self._is_one(a, b)
                    else self._under_a_name("takes", a, b) or Change("takes other arguments", True)
                    for a, b in zip(takes, new.takes, strict=True)
                    if not self._same(a, b)
                ]
                said.append(max(each, key=lambda change: (change.breaks_use, change.still == _BY_NAME)))
            else:
                said.append(Change("takes other arguments", True))
        if not self._all_same(gives, new.gives):
            pairs = [(a, b) for a, b in zip(gives, new.gives, strict=False) if not self._same(a, b)] if len(gives) == len(new.gives) else []
            each = [self._under_a_name("gives", a, b) for a, b in pairs]
            another = Change("gives something else back" if gives else "gives something back now", bool(gives))
            said.append(each[0] if each and each[0] is not None and all(each) else another)
        if (
            not said
            and not self._all_same(bounds, new.bounds)
            and any(a != b and b != ANY for a, b in zip(bounds, new.bounds, strict=True))
        ):
            said.append(Change("asks something else of its type parameters", False))
        still = " ".join(dict.fromkeys(each.still for each in said if not each.breaks_use))
        return Change(" and ".join(each.says for each in said), any(each.breaks_use for each in said), still) if said else None

    def _of_generic(self, takes: tuple[Written, ...], gives: tuple[Written, ...], new: Spelled) -> Change:
        """A function that has type parameters now. A call names none, so Go works them out from what it hands over (Go spec, "Type
        inference"): values of the types of before, and what may stand for them and has no type of its own."""
        less = len(new.takes) == len(takes) + 1 and new.takes[-1][:1] == _MORE  # which a call may leave out
        if len(new.takes) != len(takes) + less or any(
            not _parameters_in(now) and not self._same(was, now) and not self._is_one(was, now)
            for was, now in zip(takes, new.takes, strict=False)
        ):
            return Change("has type parameters now and takes other arguments", True)
        said = self._called_with([_Argument(was) for was in takes], gives, new)
        if said.breaks_use:
            return said
        unusual: dict[str, None] = {}
        for how, handed_over in self._without_types(takes, new.takes):
            this = self._called_with(handed_over, gives, new)
            written = [argument.unusual for argument in handed_over if argument.unusual]
            if this.breaks_use and not written:
                return Change(f"has type parameters now, and a call {how} does not fit them", True)
            if this.breaks_use:
                unusual.update(dict.fromkeys(f"`{each}`" for each in written))
            elif this.still == _DEPENDS:
                said = this
        unseen = any(_parameters_in(now) and not self._made(_of_each(was)) for was, now in zip(takes, new.takes, strict=False))
        still = _DEPENDS if unseen else said.still
        if unusual:
            still = f"A call with {' or '.join(unusual)}, and nothing else that says the type, does not compile any more. " + still.replace(
                "A call as", "Any other call as"
            ).replace("Whether a call", "Whether any other call")
        return replace(said, still=still)

    def _called_with(self, handed_over: Sequence[_Argument], gives: tuple[Written, ...], new: Spelled) -> Change:
        """What becomes of one call: each type parameter has to stand in what the function takes, or in the constraint of one that does."""
        found: dict[int, Written] = {}
        depends = False
        for argument, now in sorted(zip(handed_over, new.takes, strict=False), key=lambda pair: pair[0].is_constant):
            if argument.type_ is None or not _parameters_in(now):
                continue
            here = stand_for(now, argument.type_) or stand_for(now, self._made(argument.type_))
            if here is None or (not argument.is_constant and any(found.get(i, of) != of for i, of in here.items())):
                return Change("has type parameters now and takes other arguments", True)
            found = here | found  # a constant takes the type that another argument says
            is_interface = self._made(_of_each(argument.type_))[:1] in (((SIGN, "interface"),), ((BASIC, "error"),))
            depends |= is_interface and any(word in each for word in now for each in new.gives if word[1][:1] == "$")  # each call its own
        for i, bound in [*enumerate(new.bounds)] * len(new.bounds):  # `[S ~[]E, E any]`: S says what E is, and that may say more
            if i in found and bound[:1] == ((SIGN, "~"),):
                found = (stand_for(bound[1:], self._made(found[i])) or {}) | found
        if found.keys() != set(range(len(new.bounds))):
            return Change("has a type parameter now that a call does not say", True)
        args = [found[i] for i in range(len(new.bounds))]
        fits = [self._satisfies(arg, with_arguments(bound, args)) for arg, bound in zip(args, new.bounds, strict=True)]
        if False in fits:
            return Change("has type parameters now and takes other arguments", True)
        if not depends and not self._all_same(gives, tuple(with_arguments(each, args) for each in new.gives)):
            return Change("has type parameters now and gives something else back", bool(gives))
        return Change("has type parameters now", False, _DEPENDS if depends or None in fits else _GENERIC)

    def _without_types(self, takes: Sequence[Written], now: Sequence[Written]) -> Iterator[tuple[str, list[_Argument]]]:
        """Calls that hand over what has no type of its own, in words and as what Go sees of them: a constant, for which it takes a type
        that may be another one than that of before, `nil`, and a last argument that is left out."""
        ways: list[dict[str, _Argument]] = []
        for was, new in zip(takes, now, strict=False):
            here: dict[str, _Argument] = {}
            if _parameters_in(new):
                more, each = was[: len(was) - len(_of_each(was))], _of_each(was)
                made = self._made(each)
                if more:
                    here["that leaves out the last argument"] = _Argument(None)
                if made[:1] == ((BASIC, "error"),) or made[:1] in _NIL or made[:2] == ((SIGN, "["), (SIGN, "]")):
                    here["with `nil`"] = _Argument(None)
                if len(made) == 1 and (usual := _AS_A_RULE.get(made[0][1])):
                    for written, type_ in _NUMBERS.items():
                        here[f"with `{written}`"] = _Argument((*more, (BASIC, type_)), True, "" if written in usual else written)
                elif len(made) == 1 and (written := _OTHERS.get(made[0][1])):
                    here[f"with `{written}`"] = _Argument((*more, *made), True)
            ways.append(here)
        for how in dict.fromkeys(how for here in ways for how in here):
            yield how, [here.get(how, _Argument(was)) for here, was in zip(ways, takes, strict=True)]
        for written in _NUMBERS:  # each argument by what says the least of it
            weakest = [
                next((here[how] for how in here if here[how].type_ is None), None)
                or here.get(f"with `{written}`")
                or next(iter(here.values()), _Argument(was))
                for here, was in zip(ways, takes, strict=True)
            ]
            yield "with nothing that has a type", weakest

    def _made(self, words: Written) -> Written:
        """What a type with a name is made of; any other is it itself. () where that is not to be seen here."""
        if len(words) != 1 or words[0][0] != NAMED:
            return words
        at, _, name = words[0][1].rpartition(".")
        package = self.after.at(at)
        said = list(package.means.get(name, {}).values()) if package is not None else []
        made = _made_of(self.after, package, said[0]) if package is not None and len(said) == 1 and said[0].kind == "type" else None
        return self.after.written(*made) if made is not None else ()

    def _satisfies(self, given: Written, bound: Written) -> bool | None:
        """Go spec, "Satisfying a type constraint"; None where it is not worked out here."""
        if bound == ANY or self._is_one(given, bound):
            return True
        made = self._made(given)
        if bound == ((BASIC, "comparable"),):
            how, word = made[0] if made else ("", "")
            return (
                True
                if how == BASIC or word in ("*", "chan", "<-")
                else False
                if made[:2] == ((SIGN, "["), (SIGN, "]")) or word in ("map", "(")
                else None
            )
        if terms := _terms(self._made(bound) if bound[0][0] == NAMED else bound):
            each = [self._satisfies(given, term) for term in terms]
            return True if True in each else None if None in each else False
        exact = bound[1:] if bound[0] == (SIGN, "~") else bound
        if exact[0][0] == NAMED or not made or exact[0] == (SIGN, "interface"):
            return None
        given = made if exact is not bound else given
        return None if given != exact and self.after.can_be_one(given, exact) else self._same(given, exact)

    def _is_one(self, old: Written, new: Written) -> bool:
        """Whether every value of the old type is one of the new, an interface: a call hands over the same."""
        if new == ANY:
            return True
        if len(new) != 1 or new[0][0] != NAMED:
            return False
        wanted = self._members(new[0][1])
        mine = self._members(old[-1][1]) if old[-1][0] == NAMED and old[:-1] in ((), ((SIGN, "*"),)) else None
        if wanted is None or mine is None or not wanted[2]:
            return False
        (package, asked, _), (home, has, _) = wanted, mine
        if len(old) == 1 and any(m in has and has[m].of_pointer for m in asked):
            return False  # a value has only the methods that are declared for it, a pointer has those as well (Go spec, "Method sets")
        return bool(asked) and all(m in has and self._spelled(home, old[-1][1], m) == self._spelled(package, new[0][1], m) for m in asked)

    def _members(self, word: str) -> tuple[Package, dict[str, Member], bool] | None:
        """The members of a type as it is now, and whether it is an interface."""
        at, _, name = word.rpartition(".")
        package = self.after.at(at)
        if package is None or name not in package.names:
            return None
        members = self.after.members(package, name)
        return None if members.elsewhere else (package, members.found, name in package.interfaces)

    def _spelled(self, package: Package, word: str, member: str) -> Spelled | None:
        said = {
            self.after.spelled(home, meaning)
            for home, meaning in self.after.meanings(package, f"{word.rpartition('.')[2]}.{member}").values()
        }
        return said.pop() if len(said) == 1 else None

    def _of_type(self, home: Package, old: Meaning, at: Package, new: Meaning) -> Change | None:
        if old.parameters != new.parameters:
            return Change("has other type parameters", True)
        was, now = _made_of(self.before, home, old), _made_of(self.after, at, new)
        if was is None or now is None:
            return None
        if (shape := _shape(was[1])) != _shape(now[1]):
            return Change(f"is {_SHAPES[_shape(now[1])]} now, and was {_SHAPES[shape]}", True)
        if shape != "other":
            return None  # by its members
        a, b = self._today(self.before.written(*was)), self.after.written(*now)
        wider = len(a) == len(b) == 1 and a[0][0] == b[0][0] == BASIC and (a[0][1], b[0][1]) in _WIDER
        return None if wider or self._same(a, b) else Change("is made of another type", True)

    def asks_for_more(self, folder: str, name: str) -> tuple[list[str], list[str]]:
        """The methods that an interface asks for beside those of before, where others can have a type of their own that fits it; and
        the types that it is made of whose source is not on this machine."""
        old, new = self.before.package(folder), self.after.package(folder)
        if name not in old.interfaces or name not in new.interfaces:
            return [], []
        had, has = self.before.members(old, name), self.after.members(new, name)
        if any(not m[:1].isupper() for m in had.found):
            return [], []  # nobody outside can write such a method
        return [m for m in has.found if m not in had.found], had.elsewhere


_KINDS = {"function": "a function", "value": "a value", "a named type": "a value", "constant": "a constant", "type": "a type"}
_SHAPES = {"struct": "a struct", "interface": "an interface", "other": "neither a struct nor an interface"}


def _kind(side: Spelled | None, meaning: Meaning) -> str:
    """ "" where it is not known."""
    return side.kind if side is not None else "a named type" if meaning.typed else ""


def _comparable(old: Written, new: Written) -> tuple[Written, Written]:
    """Two types without what their words leave open: whether a length with a name is the number that stood there, and which methods an
    interface names that is made of others on one side alone."""
    if any(how == SIGN and word[:2] == "$ " for how, word in (*old, *new)):
        old, new = (
            tuple((SIGN, "$ ") if how == SIGN and (word[:2] == "$ " or word.isdigit()) else (how, word) for how, word in some)
            for some in (old, new)
        )
    if ((SIGN, EMBEDDED) in old) != ((SIGN, EMBEDDED) in new) and _interfaces(old) == _interfaces(new):
        return (), ()
    return old, new


def _interfaces(made: Written) -> tuple[Written, int]:
    """What stands before the first interface that is written out in a type, and how many there are."""
    sign = (SIGN, "interface")
    return (made[: made.index(sign)], made.count(sign)) if sign in made else (made, 0)


def _shape(made: tuple[str | Link, ...]) -> str:
    return str(made[0]) if made[0] in ("struct", "interface") else "other"


def _made_of(side: Surface, package: Package, meaning: Meaning) -> tuple[Package, tuple[str | Link, ...]] | None:
    """What a type is made of in the end, `type A B`, `type B struct{}`; None where that is not to be seen here."""
    passed: set[tuple[Package, str]] = set()
    while meaning.typed and isinstance(link := meaning.typed[0], Link):
        target = side.target(package, link)
        if target is not None and link.name not in target.names and not link.package:
            break  # one of the language
        said = list(target.means.get(link.name, {}).values()) if target is not None else []
        if target is None or len(said) != 1 or len(meaning.typed) > 1 or said[0].kind != "type" or (target, link.name) in passed:
            return None
        passed.add((target, link.name))
        package, meaning = target, said[0]
    return (package, meaning.typed) if meaning.typed else None
