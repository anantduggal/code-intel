"""Which files of a project hold a word, kept with the graph, so that a question for a name opens those files and no other.

It only says where to look: what stands there is read from the file as it is now. A file that is new or was changed since is held to have
every word. So a file can be named for nothing, and none that has the word is left out."""

from __future__ import annotations

import functools
import os
import re
import time
import unicodedata
import zlib
from collections.abc import Collection, Iterable, Mapping
from contextlib import closing, nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.db import GraphStore
from code_intel.freshness.seen import differs_as_before
from code_intel.skills import source
from pipeline import file_state

if TYPE_CHECKING:
    from code_intel.skills.sites import Mounts

_Rows = Mapping[str, tuple[str | None, bytes]]  # by a file's path in the graph, its stamp when it was read, and its words

#: By what belongs to a name beside letters, digits and "_" (`source.also_in_a_name`): the words as the search has them.
_WORD = {"": re.compile(r"\w+"), "$": re.compile(r"[\w$]+")}
#: How the words are cut and counted. Rows of another way are not read: what a letter is changes with the tables of Unicode, too.
CUT = f"1, Unicode {unicodedata.unidata_version}"
_BYTES = 4  # of the number of a word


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


def _with_a_row(store: GraphStore, mounts: Mounts) -> list[str]:
    """The files that the rows are of, by their paths under the folder of ``mounts``. Those of another repository can be among them."""
    paths = store.query("SELECT path FROM FileWords ORDER BY path")
    return [name for (path,) in paths if not (name := mounts.to_text(path)).startswith("/")]


def differences(store: GraphStore, places: Iterable[tuple[Path, Mounts]]) -> dict[str, tuple[list[str], list[str]]]:
    """By folder: the files that git lists there now and that have no row, and those that have one and that it does not list."""
    found = dict[str, tuple[list[str], list[str]]]()
    for root, mounts in places:
        listed, known = set(source.source_files(root)), set(_with_a_row(store, mounts))
        found[os.path.realpath(root)] = sorted(listed - known), sorted(known - listed)
    return found


def _files(store: GraphStore, root: Path, mounts: Mounts) -> Iterable[str]:
    """The files under ``root``, as `source.source_files` lists them: git is asked only where something moved since it said so."""
    difference = differs_as_before(store.path.parent, root)
    if difference is None:
        return source.source_files(root)
    more, gone = difference
    return {*_with_a_row(store, mounts), *more} - {*gone}


def _rows_of(store: GraphStore) -> _Rows:
    return {
        path: (stamp, words)
        for path, stamp, words in store.query("SELECT path, stamp, words FROM FileWords WHERE cut = :cut", {"cut": CUT})
        if words is not None and not len(words) % _BYTES
    }


def _parts(names: Iterable[str]) -> dict[str, dict[str, list[bytes]]]:
    """How a file has its words (`_WORD`) -> by name, the numbers of its words: ``$state`` is one of its own in TypeScript, and ``state`` elsewhere."""
    names = [*names]
    return {also: {name: [_number(word) for word in cut.findall(name)] for name in names} for also, cut in _WORD.items()}


def files_that_can_hold(store: GraphStore, root: Path, mounts: Mounts, names: Collection[str]) -> tuple[dict[str, set[str]], set[str]]:
    """By name, the files under ``root`` that had it when they were last read; and those of which that is not known, or not any more."""
    parts, rows = _parts(names), _rows_of(store)
    holding, unknown = {name: set[str]() for name in names}, set[str]()
    for name in _files(store, root, mounts):
        stamp, words = rows.get(mounts.to_graph(name), (None, b""))
        if stamp is None or stamp != _written(file_state.stamp(f"{root}/{name}")):
            unknown.add(name)
            continue
        for asked, numbers in parts[source.also_in_a_name(name)].items():
            if all(_has(words, number) for number in numbers):
                holding[asked].add(name)
    return holding, unknown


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
        stamp, words = self._rows.get(path, (None, None))
        if words is None or (root is not None and (stamp is None or stamp != _written(file_state.stamp(f"{root}/{path}")))):
            return True
        return any(all(_has(words, number) for number in numbers) for numbers in asked)
