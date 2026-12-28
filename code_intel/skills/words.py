"""Which files of a project hold a word, kept with the graph, so that a question for a name opens those files and no other.

It only says where to look: what stands there is read from the file as it is now. A file that is new or was changed since is held to have
every word. So a file can be named for nothing, and none that has the word is left out."""

from __future__ import annotations

import functools
import json
import os
import re
import sys
import time
import unicodedata
import zlib
from collections.abc import Collection, Iterable, Mapping, Set
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.db import GraphStore
from code_intel.freshness.seen import Seen, as_noted
from code_intel.skills import source
from pipeline import file_state

if TYPE_CHECKING:
    from code_intel.skills.sites import Mounts

_Rows = Mapping[str, tuple[list[int] | None, bytes]]  # by a file's path in the graph, its stamp when it was read, and its words

#: By what belongs to a name beside letters, digits and "_" (`source.also_in_a_name`): the words as the search has them.
_WORD = {"": re.compile(r"\w+"), "$": re.compile(r"[\w$]+")}
#: How the words are cut and counted. Rows of another way are not read: what a letter is changes with the tables of Unicode, too.
CUT = f"1, Unicode {unicodedata.unidata_version}"
_BYTES = 4  # of the number of a word
#: So many names are found faster one by one, each by a search in the bytes of a row; of more the numbers of the row are read once for all.
_FEW = 3


def _number(word: str) -> bytes:
    return zlib.crc32(word.encode()).to_bytes(_BYTES, "little")


def words_of(data: bytes, path: str) -> bytes:
    """The numbers of the words in the text of a file, one after the other."""
    return b"".join(sorted(map(_number, set(_WORD[source.also_in_a_name(path)].findall(data.decode("utf-8", errors="replace"))))))


def _has(words: bytes, number: bytes) -> bool:
    at = words.find(number)
    while at % _BYTES and at != -1:  # it begins in one number and ends in the next
        at = words.find(number, at + 1)
    return at != -1


def _written(stamp: tuple[int, ...] | None) -> str:
    """How a stamp stands in a row."""
    return str([*(stamp or ())])


def move_words(store: GraphStore, before: Mapping[str, file_state.FileState], now: Mapping[str, file_state.FileState]) -> None:
    """The update itself uses this index. Give identical files their new stamps before looking up any names."""
    store.move_words(
        (_written(state[:4]), path, _written(old[:4]))
        for path, state in now.items()
        if state.inode and (old := before.get(path)) and old.inode and old.sha256 == state.sha256 and file_state.is_source(state)
    )


def renew(store: GraphStore, places: Iterable[tuple[Path, Mounts]]) -> None:
    """Brings the rows in line with the files as they are now: only what is new or changed is read. ``places``: each folder that the graph is
    built from, with the names that its files have there (`Mounts.by_root`)."""
    known = {path: (stamp, cut) for path, stamp, cut in store.query("SELECT path, stamp, cut FROM FileWords")}
    rows, there = list[tuple[str, str, str | None, bytes | None]](), set[str]()
    for root, mounts in places:
        for name in source.source_files(root):
            path, now = root / name, time.time_ns()  # before the stamp: a change after this moment must not look old
            there.add(stored := mounts.to_graph(name))
            stamp = file_state.stamp(path)
            if known.get(stored) == (_written(stamp), CUT):
                continue
            data = source._read(f"{root}/{name}")
            too_fresh = stamp is None or max(stamp[2:]) > now - file_state.CLOCK_TICK_NS  # the next change can leave the same one
            rows.append((stored, CUT, None if too_fresh else _written(stamp), None if data is None else words_of(data, name)))
    store.renew_words(rows, known.keys() - there)


def _with_a_row(store: GraphStore, mounts: Mounts) -> Mapping[str, str]:
    """The files that the rows are of: by their paths in the graph, those under the folder of ``mounts``. Those of another repository can be
    among them."""

    def named() -> dict[str, str]:
        paths = store.query("SELECT path FROM FileWords ORDER BY path")
        return {path: name for (path,) in paths if not (name := mounts.to_text(path)).startswith("/")}

    return store.once(("files with a row", mounts), named)


def differences(store: GraphStore, places: Iterable[tuple[Path, Mounts]]) -> dict[str, tuple[list[str], list[str]]]:
    """By folder: the files that git lists there now and that have no row, and those that have one and that it does not list."""
    found = dict[str, tuple[list[str], list[str]]]()
    for root, mounts in places:
        listed, known = set(source.source_files(root)), set(_with_a_row(store, mounts).values())
        found[os.path.realpath(root)] = sorted(listed - known), sorted(known - listed)
    return found


def _files(store: GraphStore, root: Path, mounts: Mounts, seen: Seen | None) -> Mapping[str, str]:
    """The files under ``root``, as `source.source_files` lists them, by their paths in the graph: git is asked only where something moved
    since it said so. ``seen``: the look that was taken for this question; without one it is taken here."""
    if seen is None or seen.graph.absolute() != store.path.parent.absolute():
        seen = as_noted(store.path.parent, names_alone=True)
    difference = seen.differs(root) if seen is not None else None
    if difference is None:
        return {mounts.to_graph(name): name for name in source.source_files(root)}
    more, gone = difference
    known = _with_a_row(store, mounts)
    if not (more or gone):
        return known
    left = {*gone}
    return {path: name for path, name in known.items() if name not in left} | {mounts.to_graph(name): name for name in more}


def _rows_of(store: GraphStore) -> _Rows:
    return {
        path: (json.loads(stamp) if stamp is not None else None, words)
        for path, stamp, words in store.query("SELECT path, stamp, words FROM FileWords WHERE cut = :cut", {"cut": CUT})
        if words is not None and not len(words) % _BYTES
    }


def _parts(names: Iterable[str]) -> dict[str, dict[str, list[bytes]]]:
    """How a file has its words (`_WORD`) -> by name, the numbers of its words: ``$state`` is one of its own in TypeScript, and ``state`` elsewhere."""
    names = [*names]
    return {also: {name: [_number(word) for word in cut.findall(name)] for name in names} for also, cut in _WORD.items()}


def files_that_can_hold(
    store: GraphStore, root: Path, mounts: Mounts, names: Collection[str], seen: Seen | None = None
) -> tuple[dict[str, set[str]], set[str], dict[str, list[int] | None]]:
    """By name, the files under ``root`` that had it when they were last read; and those of which that is not known, or not any more,
    and the stamps to check when opening a file for only some of the names. ``seen``:
    what the look at the disk found that was taken for this question: a stamp that it has is not taken again."""
    rows, files = store.once("rows of FileWords", lambda: _rows_of(store)), _files(store, root, mounts, seen)
    unknown = {path for path in files if not _is_as_read(rows.get(path), f"{root}/{files[path]}", seen)}
    having = _having(store, rows, names)
    holding = {name: {files[path] for path in having[name] if path in files and path not in unknown} for name in names}
    stamps = {files[path]: rows[path][0] for path in files if path not in unknown}
    return holding, {files[path] for path in unknown}, stamps


def _having(store: GraphStore, rows: _Rows, names: Collection[str]) -> dict[str, Set[str]]:
    """By name, the files, by their paths in the graph, whose row has it."""

    def by_cut() -> dict[str, list[tuple[str, bytes]]]:
        return {also: [(path, words) for path, (_, words) in rows.items() if source.also_in_a_name(path) == also] for also in _WORD}

    @functools.cache  # the first name that was not asked for before looks for all of them
    def found() -> dict[str, set[str]]:
        having = {name: set[str]() for name in names}
        for also, numbers in _parts(names).items():
            each = store.once("words by how they are cut", by_cut)[also]
            for name, paths in (_one_by_one if len(names) <= _FEW else _in_one_pass)(each, numbers).items():
                having[name] |= paths
        return having

    return {name: store.once(("files that have", name), lambda name=name: found()[name]) for name in names}


def _one_by_one(rows: Collection[tuple[str, bytes]], numbers: Mapping[str, list[bytes]]) -> dict[str, set[str]]:
    """By name, the paths of the rows that have all the numbers of its words; of each row for a name without one, ``$`` where that is no letter."""
    return {
        name: {path for path, words in rows if all(number in words and _has(words, number) for number in its)}
        for name, its in numbers.items()
    }


def _in_one_pass(rows: Collection[tuple[str, bytes]], numbers: Mapping[str, list[bytes]]) -> dict[str, set[str]]:
    """The same: each row is read once, however many names there are."""
    of = {name: {int.from_bytes(number, sys.byteorder) for number in its} for name, its in numbers.items()}
    there = {number: set[str]() for its in of.values() for number in its}
    asked = frozenset(there)
    for path, words in rows:
        for number in asked.intersection(memoryview(words).cast("I")):
            there[number].add(path)
    return {name: set.intersection(*(there[number] for number in its)) if its else {path for path, _ in rows} for name, its in of.items()}


def _is_as_read(row: tuple[list[int] | None, bytes] | None, path: str, seen: Seen | None) -> bool:
    """Whether the file is the one still of which the row says the words."""
    if row is None or row[0] is None:
        return False
    return row[0] == (seen.stamp(path) if seen is not None else [*(file_state.stamp(path) or ())])


@dataclass(frozen=True)
class Directory:
    """The rows of a stored graph, for who has a list of its files at hand: an update, a review. ``db``: without one nothing is known."""

    db: Path | None = None

    @functools.cached_property
    def _rows(self) -> _Rows:
        with closing(GraphStore(self.db)) if self.db is not None else nullcontext() as store:
            if store is None or not store.is_readable():
                return {}
            store.init_db(read_only=True)
            return _rows_of(store)

    def that_can_say(self, names: Iterable[str], files: Iterable[str], root: Path | None) -> set[str]:
        """Those of the ``files``, by their paths in the graph, that can have one of the names in their text: only they need to be read.
        ``root``: where they are now; a file that is not as it was read there can have every word. None for the files of a commit, which
        stay what they are."""
        parts = _parts(names)
        return {path for path in files if self._can_say(path, parts[source.also_in_a_name(path)].values(), root)}

    def _can_say(self, path: str, asked: Iterable[list[bytes]], root: Path | None) -> bool:
        row = self._rows.get(path)
        if row is None or (root is not None and not _is_as_read(row, f"{root}/{path}", None)):
            return True
        return any(all(_has(row[1], number) for number in numbers) for numbers in asked)
