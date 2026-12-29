"""Which entries of its tables a language looked up while it worked something out, so that an update works out again only what stands on an
entry that is another one now.

An entry is what the tables of a project say under one name: a function, a type with all that it has, a package. A name under which nothing
stood was looked up as well: the day that it comes, the answer is another one. Nothing else has to be known, neither the words of a file nor
what refers to what: whoever goes on from one entry to the next looks up that one, too.

This holds only where no look-up is missed. So the tables note it themselves (:class:`Watched`), and an answer that is kept for the next who
asks keeps what it stands on, and hands it on (:class:`Answers`).
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping, Set
from contextlib import contextmanager
from typing import Generic, TypeVar, overload

#: Where it stands, a package or a crate, and its name there; "" for the place itself.
Entry = tuple[str, str]

K = TypeVar("K")
V = TypeVar("V")
D = TypeVar("D")


class Reads:
    """The entries looked up so far, for whoever is at work."""

    def __init__(self) -> None:
        self.now: set[Entry] = set()

    @contextmanager
    def apart(self) -> Iterator[set[Entry]]:
        """What is looked up in here, by itself: it does not count for what goes on around it."""
        around, self.now = self.now, set[Entry]()
        try:
            yield self.now
        finally:
            self.now = around


class Answers(Generic[K, V]):
    """Answers by what was asked. Who gets one that was worked out for somebody else has read what that one read."""

    def __init__(self, reads: Reads) -> None:
        self._reads = reads
        self._known: dict[K, tuple[V, frozenset[Entry]]] = {}

    def of(self, asked: K, work: Callable[[], V]) -> V:
        known = self._known.get(asked)
        if known is None:
            with self._reads.apart() as read:
                answer = work()
            known = self._known[asked] = answer, frozenset(read)
        self._reads.now |= known[1]
        return known[0]

    def hold(self, asked: K, answer: V, read: Set[Entry]) -> None:
        """What anybody gets who asks while the answer is being worked out, for something that stands on itself."""
        self._known[asked] = answer, frozenset(read)

    def clear(self) -> None:
        self._known.clear()


class _Entries(dict[K, Entry]):
    """The entry to which each key of a table belongs, worked out once."""

    def __init__(self, entry_of: Callable[[K], Entry]) -> None:
        super().__init__()
        self._entry_of = entry_of

    def __missing__(self, key: K) -> Entry:
        entry = self[key] = self._entry_of(key)
        return entry


class Watched(dict[K, V]):
    """A table that notes each look-up. Not a walk over all of it: nothing that is worked out for one file may need one."""

    def __init__(self, table: Mapping[K, V], reads: Reads, entry_of: Callable[[K], Entry]) -> None:
        super().__init__(table)
        self._reads, self._entries = reads, _Entries(entry_of)

    def __getitem__(self, key: K) -> V:
        self._reads.now.add(self._entries[key])
        return dict.__getitem__(self, key)

    @overload
    def get(self, key: K, default: None = None, /) -> V | None: ...
    @overload
    def get(self, key: K, default: V, /) -> V: ...
    @overload
    def get(self, key: K, default: D, /) -> V | D: ...
    def get(self, key: K, default: object = None, /) -> object:
        self._reads.now.add(self._entries[key])
        return dict.get(self, key, default)

    def __contains__(self, key: object) -> bool:
        self._reads.now.add(self._entries[key])  # pyright: ignore[reportArgumentType]
        return dict.__contains__(self, key)
