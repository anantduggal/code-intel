"""Methods that a type has only through an impl for a type parameter: `impl<T: Named> Tag for T` gives `tag` to each type that is `Named`.

Rust comes to them after the type's own methods and those of the traits written for it. Whether a type meets the bounds is read from the
project: a trait of the workspace by its impls, these included; a trait of std or of another crate by the impl or the derive that the
project writes. What nobody here can say, whether a type of another crate is a `Future`, makes the method a possible one.

A method is asked by its name: of the impls that give it, those count whose trait is in scope and whose bounds the type meets, by an impl
written for it or by another of these. The impls are kept by name and by bound, so that many types, many traits and many impls cost
their sum and not their product.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, NamedTuple

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable
    from collections.abc import Set as AbstractSet

    from pipeline.languages.rust import Item, Module, _RepoState

#: Bounds that a type meets unless it says otherwise, or that say nothing of its methods (Rust Reference, special types and traits).
_MET_BY_ITSELF = frozenset({"Sized", "Send", "Sync", "Unpin", "UnwindSafe", "RefUnwindSafe", "Any"})
#: Traits of std that a type can have by an impl for a type parameter in std itself: `Into` by `From`, `ToString` by `Display`.
_BY_STD_ITSELF = frozenset(
    {"Into", "TryInto", "TryFrom", "From", "Borrow", "BorrowMut", "ToOwned", "ToString", "IntoIterator", "IntoFuture", "Pattern"}
)
_STEPS = 4  # from one such impl to the next: `impl<T: A> B for T`, `impl<T: B> C for T`


class Bounds(NamedTuple):
    """What a type parameter has to be."""

    own: tuple[Item, ...]  # the traits of the workspace
    outside: tuple[str, ...]  # the others, by their last name


class Blanket(NamedTuple):
    """`impl<T: Named + Clone> Tag for T`, with ``trait`` as the item, and what T has to be."""

    trait: Item
    members: dict[str, Item]
    bounds: Bounds


class Asked(NamedTuple):
    """The type that a method is asked of. What nobody here can say of it is None."""

    may_have: AbstractSet[int]  # the ids of the workspace's traits that are written for it, or can be
    has: Callable[[Item], bool | None]  # whether one of these is
    written: Callable[[str], bool | None]  # whether it has a trait of another crate, by its name
    of_std: bool = False  # then it can have a method of that name that is not in the code


class Offered(NamedTuple):
    methods: list[Item]
    sure: bool


class _Offers(NamedTuple):
    """The impls that give a method of one name, by their number in the order of the source."""

    by_bound: dict[int, list[int]]  # those for whoever has a trait, by that trait: it is written for each type that has it
    others: list[int]


class Blankets:
    """The impls for a type parameter in a workspace. ``trait_of`` resolves a trait's path in a module, None for one of another crate;
    ``member`` gives a trait's own method, a supertrait's too."""

    def __init__(self, st: _RepoState, trait_of: Callable[[Module, str], Item | None], member: Callable[[Item, str], Item | None]) -> None:
        self._trait_of, self._member = trait_of, member
        self._all: list[Blanket] = []
        self._of_trait: dict[int, list[Blanket]] = defaultdict(list)
        for written in st.blankets:
            trait = trait_of(written.module, "::".join(written.trait))
            if trait is not None:
                blanket = Blanket(trait, written.members, self.bounds(written.module, written.bounds))
                self._all.append(blanket)
                self._of_trait[id(trait)].append(blanket)
        self._offers: dict[str, _Offers] = defaultdict(lambda: _Offers(defaultdict(list), []))
        for number, blanket in enumerate(self._all):
            written_only = next((trait for trait in blanket.bounds.own if id(trait) not in self._of_trait), None)
            methods = {name for name, members in blanket.trait.members.items() if any(m.kind == "method" for m in members)}
            for name in methods | blanket.members.keys():
                offers = self._offers[name]
                (offers.others if written_only is None else offers.by_bound[id(written_only)]).append(number)

    @property
    def any(self) -> bool:
        return bool(self._all)

    def bounds(self, module: Module, written: Iterable[str]) -> Bounds:
        own: list[Item] = []
        outside: list[str] = []
        for bound in written:
            path = bound.split("<", 1)[0].split("(", 1)[0].replace(" ", "")
            last = path.rsplit("::", 1)[-1]
            if bound.startswith(("'", "?")) or last in _MET_BY_ITSELF:
                continue
            found = self._trait_of(module, path)
            if found is not None:
                own.append(found)
            else:
                outside.append(last)
        return Bounds(tuple(own), tuple(outside))

    def offered(self, asked: Asked, name: str, in_scope: AbstractSet[int] | None) -> Offered | None:
        """The methods ``name`` that the type has so, of the traits that are ``in_scope`` (all where it is None); sure where it is one and
        its bounds are met."""
        offers = self._offers.get(name)
        if offers is None:
            return None
        numbers = [*offers.others, *(number for bound in offers.by_bound.keys() & asked.may_have for number in offers.by_bound[bound])]
        methods: dict[int, tuple[Item, bool]] = {}
        for blanket in map(self._all.__getitem__, sorted(numbers)):
            if in_scope is not None and id(blanket.trait) not in in_scope:
                continue
            if asked.has(blanket.trait):  # `impl<T: Kill> Kill for &mut T`: what is `Kill` by itself has a `kill` that Rust comes to first
                continue
            met = self.meets(asked, blanket.bounds)
            method = blanket.members.get(name) or self._member(blanket.trait, name)
            if met is False or method is None or (met is None and asked.of_std and not asked.may_have):
                continue
            methods[id(method)] = method, bool(met) or methods.get(id(method), (method, False))[1]
        if not methods:
            return None
        certain = [method for method, sure in methods.values() if sure]
        return Offered(certain or [method for method, _sure in methods.values()], sure=len(certain) == 1)

    def meets(self, asked: Asked, bounds: Bounds, steps: int = _STEPS) -> bool | None:
        """Whether a type has all these traits; None where nobody here can say it of one."""
        return all_of([*(self._has(asked, trait, steps) for trait in bounds.own), *map(asked.written, bounds.outside)])

    def _has(self, asked: Asked, trait: Item, steps: int) -> bool | None:
        own = asked.has(trait)
        if own or steps == 0:
            return own
        return any_of([own, *(self.meets(asked, blanket.bounds, steps - 1) for blanket in self._of_trait.get(id(trait), ()))])


def by_std_itself(name: str) -> bool:
    """Whether a type can have this trait of std though nothing in its own crate says so."""
    return name in _BY_STD_ITSELF


def all_of(said: Iterable[bool | None]) -> bool | None:
    said = list(said)
    return False if False in said else None if None in said else True


def any_of(said: Iterable[bool | None]) -> bool | None:
    said = list(said)
    return True if True in said else None if None in said else False
