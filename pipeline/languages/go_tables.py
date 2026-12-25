"""Which files of a Go project an update has to follow the calls of again.

The call tracer (`_CallWalker` in go.py) learns of other files only from the tables that `parse` leaves, and always at a name that stands in
the file itself or in a table entry that it was led to by such a name. So an update compares the tables, entry by entry, with those of the
last build: a file is followed again if it has a word with the name of an entry which differs, or which refers, through however many steps, to
one that differs. A word is any identifier, whatever it means there: that can bring in a file for nothing, and leave none out.

It is the tables that are compared and not the text of what changed: a text can be the same and mean something else.

Two questions go by no name. Which types fit an interface is worked out anew for the whole project in every update. And a call of a method
that an interface has from another module (`w.Write` of an `http.ResponseWriter`) has a link only if some type of the project brings that
method: each file keeps what it asked so, and is followed again if an answer is another one now (:attr:`Tables.asks`).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence, Set
from dataclasses import dataclass, field, fields, is_dataclass
from functools import cached_property
from typing import TYPE_CHECKING, Any

from pipeline.languages.go_types import TYPE_PARAMETER, TypeRef

if TYPE_CHECKING:
    from pipeline.languages.go import Given, GoFile, GoPackage, GoPlugin

#: To be raised when the tables, or how they are spelled here, mean something else: then an update follows all files once.
VERSION = 5
_ENTRIES = (
    "funcs",
    "tagged_funcs",
    "func_types",
    "types",
    "aliased",
    "var_types",
    "held",
    "var_values",
    "given",
    "shapes",
    "ranks",
    "declared",
)
_WORD = re.compile(r"[^\W\d]\w*")
_NAMED = re.compile(r"([^\s(),*\[\]]+)\.([^\W\d]\w*)")  # a type in the text of a signature: `net/http.Handler`

Entry = tuple[str, str]  # the import path of a package, and a name of it; "": that the package is there at all
Ask = tuple[str, str, str]  # a package, an interface of it, and a method that this has from another module


@dataclass
class Tables:
    """What a build keeps for the next update."""

    version: int = VERSION
    entries: dict[str, dict[str, str]] = field(default_factory=dict)  # import path -> name -> a digest of all that is known of it
    files: dict[str, str] = field(default_factory=dict)  # path -> a digest of what names mean in it: its imports, its build
    asks: dict[str, tuple[Ask, ...]] = field(default_factory=dict)  # path -> what its calls asked, see `GoPlugin.outside_method`
    brought: frozenset[Ask] = frozenset()  # those of them for which a type of the project has the method
    others: dict[str, str] = field(default_factory=dict)  # packages of other modules that were looked for -> a digest of what is there
    always: frozenset[str] = frozenset()  # files that asked it of an interface written in place, which has no name to ask by again

    def as_data(self) -> dict[str, Any]:
        """As a database can keep it: text, numbers, lists, and mappings by text."""
        return {
            "version": self.version,
            "entries": self.entries,
            "files": self.files,
            "asks": {path: [list(ask) for ask in asks] for path, asks in self.asks.items()},
            "brought": [list(ask) for ask in sorted(self.brought)],
            "others": self.others,
            "always": sorted(self.always),
        }

    @classmethod
    def of_data(cls, said: Mapping[str, Any]) -> Tables:
        def ask(words: list[str]) -> Ask:
            package, interface, method = words
            return package, interface, method

        return cls(
            said["version"],
            said["entries"],
            said["files"],
            {path: tuple(map(ask, asks)) for path, asks in said["asks"].items()},
            frozenset(map(ask, said["brought"])),
            said["others"],
            frozenset(said["always"]),
        )


Told = tuple[str, str]  # of a package: the key of all that its entries come from, and what each of them refers to, as a text


@dataclass
class Compared:
    """The tables of this build, and what each entry refers to."""

    tables: Tables
    told: dict[str, Told]  # by import path; the key "" is that of none

    @cached_property
    def refers(self) -> dict[Entry, set[Entry]]:
        """Read only when an entry differs: after most edits none does."""
        out: dict[Entry, set[Entry]] = {}
        for path, (_key, text) in self.told.items():
            others, of = json.loads(text)
            entries = [(package, name) for package, name in others]
            out |= {(path, name): {entries[i] for i in found} for name, found in of.items()}
        return out


def top(name: str) -> str:
    """The name of the package that a table's key belongs to: `Cart` of `Cart.Total`, `row` of a function's own type `row#…`."""
    return name.partition(".")[0].partition("#")[0]


class _Speller:
    """Writes a value of the tables out in full, and notes what it refers to. ``==`` leaves out parts of a type that matter here."""

    def __init__(self) -> None:
        self.out: list[str] = []
        self.refers: set[Entry] = set()

    def spell(self, value: Any) -> None:
        put = self.out.append
        if value is None or isinstance(value, (bool, int)):
            put(f"{value};")
        elif isinstance(value, str):
            put(f"{len(value)}'{value}")
            if "." in value:
                self.refers.update((path, name) for path, name in _NAMED.findall(value))
        elif isinstance(value, bytes):
            put(f"{len(value)}b{value.decode('utf-8', errors='replace')}")
        elif isinstance(value, TypeRef):
            put("T")
            if value.pkg != TYPE_PARAMETER:
                self.refers.update(((value.pkg, top(value.name)), (value.pkg, "")))
            for part in (value.pkg, value.name, value.args, value.keys):
                self.spell(part)
        elif isinstance(value, Mapping):
            put("{")
            for key, held in value.items():
                self.spell(key)
                self.spell(held)
            put("}")
        elif isinstance(value, (set, frozenset)):
            self.spell(sorted(value))
        elif isinstance(value, (tuple, list)):
            put("(")
            for each in value:
                self.spell(each)
            put(")")
        elif (kind := type(value).__name__) == "GoFile":
            self.spell((value.path, value.condition, value.release))
        elif kind == "Given":
            self._given(value)
        else:
            assert is_dataclass(value), f"{kind} in a table of the Go plug-in is not known here"
            put(kind)
            for each in fields(value):
                self.spell(getattr(value, each.name))

    def _given(self, given: Given) -> None:
        """The value that a variable has its type from is worked out only when somebody asks, by what its words mean in its file."""
        source, file = given.source.decode("utf-8", errors="replace"), given.file
        self.spell((file, given.source, given.result, given.written, given.start if "interface" in source else ()))
        words = set(_WORD.findall(source))
        paths = {word: path for word in words if (path := file.imports.get(word)) is not None}
        homes = {word: file.home(word) for word in words}
        self.spell(sorted(paths.items()))
        self.spell(sorted(homes.items()) if file.dot_imports else ())
        self.refers.update((homes[word], word) for word in words)
        self.refers.update((path, word) for paths_of in paths.values() for path in paths_of.split("|") for word in ("", *words))

    def digest(self) -> str:
        return hashlib.blake2b("".join(self.out).encode("utf-8", errors="surrogatepass"), digest_size=8).hexdigest()


def spelled(value: Any) -> str:
    speller = _Speller()
    speller.spell(value)
    return "".join(speller.out)


def _entries_of(plugin: GoPlugin, path: str, package: GoPackage) -> tuple[dict[str, str], str]:
    """A digest for each name of a package, and what each refers to, as `Compared.refers` reads it."""
    said, refers = {}, {}
    of: dict[str, list[tuple[str, str]]] = defaultdict(list)  # name -> the tables and keys that say something of it
    for table in _ENTRIES:
        for key in getattr(package, table):
            of[top(key)].append((table, key))
    for name, places in of.items():
        speller = _Speller()
        for table, key in places:
            held = getattr(package, table)[key]
            speller.spell((table, key, held))
            if table == "declared":
                speller.spell([plugin._sigs.get(node) for node, _condition in held])
        speller.spell(plugin._alias_keys.get(f"{path}.{name}", ()))
        said[name], refers[name] = speller.digest(), speller.refers - {(path, name)}
    said[""] = ""
    others = {entry: i for i, entry in enumerate(sorted(set().union(*refers.values())))}
    return said, json.dumps(
        [list(others), {name: sorted(others[entry] for entry in found) for name, found in refers.items()}], separators=(",", ":")
    )


def compared(
    plugin: GoPlugin, keys: Mapping[str, str], entries: Mapping[str, dict[str, str]], told: Mapping[str, Sequence[str]]
) -> Compared:
    """The tables as `parse` left them: before anything is worked out that waits for a question. ``keys``: of all that the entries of a
    package come from; where the last build had the same one, its ``entries`` and what was ``told`` of them are taken over."""
    out = Compared(Tables(), {})
    tables = out.tables
    unsure = sorted((word, meant) for word, meant in plugin._meant.items() if "|" in word)  # see `_unalias_signatures`
    for path, package in plugin._packages.items():
        key = keys.get(path, "")
        was, text = told.get(path, ("", ""))
        if key and key == was:
            tables.entries[path], out.told[path] = entries[path], (key, text)
        else:
            tables.entries[path], text = _entries_of(plugin, path, package)
            out.told[path] = key, text
    for path, file in plugin._files.items():
        speller = _Speller()
        speller.spell(_meaning(plugin, file))
        if "|" in file.unlisted:
            speller.spell(unsure)
        tables.files[path] = speller.digest()
    return out


def _meaning(plugin: GoPlugin, file: GoFile) -> tuple[object, ...]:
    """What the names in a file mean, as far as other files decide it."""
    package: GoPackage = file.package
    paths = sorted({path for said in (*file.imports.values(), *file.dot_imports) for path in said.split("|")})
    beside_dots = (sorted(file.dots.items()), sorted(file.declares)) if file.dot_imports else ()  # sets, in the order of this process
    names = (file.imports, file.either, file.dot_imports, file.unlisted, beside_dots)
    return (
        package.import_path,
        package.name,
        package.hides,
        names,
        file.condition,
        file.rank,
        file.release,
        [(p in plugin._packages, plugin.is_of_a_library(p)) for p in paths],
    )


def has_a_word_of(source: bytes, names: Set[str]) -> bool:
    return not names.isdisjoint(_WORD.findall(source.decode("utf-8", errors="replace")))


def to_follow(
    now: Compared,
    before: Tables,
    changed: Iterable[str],
    outside: Set[str],
    files: Mapping[str, GoFile],
    source: Callable[[GoFile], str],
    brought: Callable[[Ask], bool],
) -> set[str]:
    """The files whose calls are followed again; ``changed``: those whose text is another one; ``outside``: the packages of other modules
    that are, or that import one: a file that imports such a package can mean another thing by any of its names."""
    as_it_was = {ask: brought(ask) == (ask in before.brought) for asks in before.asks.values() for ask in asks}
    follow = {path for path, said in now.tables.files.items() if before.files.get(path) != said}
    follow |= {path for path, asks in before.asks.items() if not all(as_it_was[ask] for ask in asks)}
    follow |= {path for path, file in files.items() if outside and not outside.isdisjoint(homes_of(file))}
    follow = (follow | set(changed) | before.always) & files.keys()
    hit = set(_differing(now.tables.entries, before.entries))
    hit |= {entry for entry, others in now.refers.items() if outside and any(path in outside for path, _name in others)}
    users: dict[Entry, list[Entry]] = defaultdict(list)
    for entry, others in now.refers.items() if hit else ():
        for other in others:
            users[other].append(entry)
    todo = list(hit)
    while todo:
        for user in users[todo.pop()]:
            if user not in hit:
                hit.add(user)
                todo.append(user)
    names: dict[str, set[str]] = defaultdict(set)
    for path, name in hit:
        names[path].add(name)
    for path, file in files.items():
        if path in follow:
            continue
        homes = homes_of(file)
        wanted: set[str] = set().union(*(names[home] for home in homes if home in names))
        if wanted and not wanted.isdisjoint(_WORD.findall(source(file))):
            follow.add(path)
    return follow


def homes_of(file: GoFile) -> set[str]:
    """The packages whose names a file can say: its own and those it imports."""
    said = (*file.imports.values(), *file.dot_imports, file.unlisted)
    return {file.package.import_path, *(path for paths in said for path in paths.split("|"))}


def _differing(now: Mapping[str, Mapping[str, str]], before: Mapping[str, Mapping[str, str]]) -> Iterator[Entry]:
    for path in now.keys() | before.keys():
        here, there = now.get(path, {}), before.get(path, {})
        yield from ((path, name) for name in here.keys() | there.keys() if here.get(name) != there.get(name))
