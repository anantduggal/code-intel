"""Files of a project that it gives to a package: the folder of the migrations, the glob of the entities, the file of a job. The package
loads them, and which exports it takes only the package knows. So the project itself has to say what is in use, and it does:

1. A path that means one file: all that it exports is in use, also what it passes on from others (``export * from "./cart"``).
2. A folder or a glob of which no file is imported by the rest of the project: the package loads them, all is in use.
   In the settings that a file exports for a tool, both may be in use and no more: ``schema: "./src/db.ts"`` is loaded, but the
   ``files: ["src/legacy/*.ts"]`` of a linter are only read, and the project does not say which it is.
3. One of which some are imported: a folder of routes with a helper in it, or all sources, which a tool only reads for its own ends. What
   nobody imports may be in use where the project shows that the package asks for it (:func:`_asked_for`): the glob asks for the files by
   a part of their name, ``*.entity.ts``; the file itself imports that package; or the name, ``default``, ``up``, is one that the files
   of this folder have in common and that the project hardly takes from them. Everything else is judged as without the package.
4. A path under a name that the imports of the project begin with (``"@": "./src"``) is an alias and gives nothing away.

Tests are no files of the rest of the project here: that a test imports a migration does not say who runs it.
"""

from __future__ import annotations

import posixpath
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline.globs import Glob, fixed_start, literal
from pipeline.languages.of_file import is_written_in
from pipeline.languages.ts_loads import with_endings
from pipeline.languages.ts_outside import all_passed_on
from pipeline.test_paths import is_test_path
from pipeline.ts_parser import NAMED_TOO

_GLOB = re.compile(r"[*?\[{]|[@+!]\(")
_REGEX = re.compile(r"[\\^$.*+?()\[\]{}|]")
_DEFAULT = "default"


class Handed(NamedTuple):
    """A text that may be a path of the project: a file, a folder or a glob. One that means no source file says nothing."""

    text: str
    bases: tuple[str, ...]  # the folders from which a relative one may start, the likeliest first; "" is the root of the repository
    reason: str  # ``is given to umzug in src/migrate.ts:3``
    by: str = ""  # the file that says it: a folder that has it, too, is the project itself
    names: tuple[str, ...] = ()  # the key that it stands under, and the texts beside it
    package: str = ""  # the one that gets it, where it is known
    is_setting: bool = False  # a tool finds it in what a file exports, and may only read the files


@dataclass
class _File:
    exports: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))  # name -> the symbol, a class with its methods
    takes: set[str] = field(default_factory=set)  # what it imports: the texts behind ``from``
    taken: set[str] = field(default_factory=set)  # the names that other files import from it
    users: set[str] = field(default_factory=set)  # the files that import it
    passed_on: set[str] = field(default_factory=set)  # the symbols that it exports from others, and of an ``export *`` the files


def handed_over(graph: KnowledgeGraph, handed: Iterable[Handed]) -> tuple[dict[str, str], dict[str, str]]:
    """(symbol -> why it is in use, symbol -> why it may be)."""
    handed = list(handed)
    if not handed:
        return {}, {}
    files = _files(graph)
    passed_on = {path: file.passed_on for path, file in files.items()}

    def named_exports(path: str) -> set[str]:
        return _symbols([files[path]], files[path].exports.keys() - {_DEFAULT})

    specifiers = {str(item["source"]) for n in graph.iter_nodes() if n.kind == NodeKind.FILE for item in _imports(n)}
    used: dict[str, str] = {}
    perhaps: dict[str, str] = {}
    for one in handed:
        if any(_is_alias(name, specifiers) for name in one.names):
            continue
        meant, is_file, globs = _meant(one, files)
        lone = [path for path in meant if not files[path].users]
        if is_file or (lone and len(lone) == len(meant)):
            others = all_passed_on(meant, passed_on, named_exports) if is_file else set()
            for symbol in _symbols(files[path] for path in meant) | others:
                (perhaps if one.is_setting else used).setdefault(symbol, one.reason)
        elif lone and ("/" in one.text or "." in one.text):  # a word alone, ``app``, need not be a path
            for symbol in _asked_for(one.package, globs, {path: files[path] for path in meant}):
                perhaps.setdefault(symbol, one.reason)
    return used, {symbol: reason for symbol, reason in perhaps.items() if symbol not in used}


def _asked_for(package: str, globs: list[str], files: Mapping[str, _File]) -> set[str]:
    """What a package may ask a folder or a glob for of which the project imports some files itself."""
    lone = {path: file for path, file in files.items() if not file.users}
    if globs and _asks_by_name(globs, files):
        return _symbols(lone.values())
    own = _symbols(file for file in lone.values() if package and any(_is_of(text, package) for text in file.takes))
    having: dict[str, list[_File]] = defaultdict(list)
    for file in files.values():
        for name in file.exports:
            having[name].append(file)
    # A loader asks each file for the same. Of a name that the project takes from most of the files the project is the user.
    names = {name for name, those in having.items() if len(those) > 1 and 2 * sum(name in file.taken for file in those) < len(those)}
    if all(file.users <= files.keys() for file in files.values()):  # nobody else comes in: one route, and the helper that it imports
        names |= set.intersection(*(set(file.exports) for file in lone.values()))
    loaded = _symbols(file for file in lone.values() if names & file.exports.keys())  # with its ``default`` the package has the rest, too
    return own | loaded | _symbols(files.values(), names)


def _asks_by_name(globs: Iterable[str], files: Iterable[str]) -> bool:
    """Whether a glob asks for the files by more than their ending: ``**/*.entity.ts`` does not mean every other file beside them."""
    others = {posixpath.join(posixpath.dirname(file), f"\1{posixpath.splitext(file)[1]}") for file in files}
    return not _matching(globs, others)


def _is_of(specifier: str, package: str) -> bool:
    return specifier == package or specifier.startswith(f"{package}/")


def _imports(node: Node) -> list[dict[str, Any]]:
    return (node.metadata or {}).get("imports", [])


def _taken(item: Mapping[str, Any], exports: Collection[str]) -> set[str]:
    """The names that an import takes from a file: all of them with ``* as``, and where the whole file is loaded."""
    names = {_DEFAULT if one.get("default") else str(one["name"]) for one in item["specifiers"]}
    return {*exports} if item.get("whole") or any(name.startswith("*") for name in names) else names


def is_module(node: Node) -> bool:
    """Whether a file can be loaded by a path that is handed over."""
    return is_written_in(node, "typescript", (".ts", ".tsx", ".js", ".jsx", ".mts", ".cts", ".mjs", ".cjs"))


def _files(graph: KnowledgeGraph) -> dict[str, _File]:
    """The source files of TypeScript and JavaScript that are no tests."""

    def is_test(node: Node) -> bool:
        return bool(node.is_test) or is_test_path(node.file_path)

    nodes = {n.id: n for n in graph.iter_nodes()}
    files: dict[str, _File] = {}
    for node in nodes.values():
        if node.kind == NodeKind.FILE and is_module(node) and not is_test(node):
            files[node.file_path] = _File(takes={str(item["source"]) for item in _imports(node)})
    for node in nodes.values():
        marks = node.metadata or {}
        if node.file_path in files and marks.get("exported"):
            owner = node.id.split(":")[1].split(".")[0]
            files[node.file_path].exports[_DEFAULT if marks.get("default_export") else owner].add(node.id)
            if marks.get(NAMED_TOO):
                files[node.file_path].exports[owner].add(node.id)
    for edge in graph.get_edges(EdgeType.IMPORTS):
        source, target = nodes.get(edge.source_id), nodes.get(edge.target_id)
        if (
            source is not None
            and target is not None
            and target.file_path in files
            and source.file_path != target.file_path
            and not is_test(source)
        ):
            file = files[target.file_path]
            file.users.add(source.file_path)
            said = (edge.metadata or {}).get("source_specifier")
            if (edge.metadata or {}).get("reexport") and source.file_path in files:
                is_whole = any(item["source"] == said and item.get("reexport") and not item["specifiers"] for item in _imports(source))
                if target.kind != NodeKind.FILE or is_whole:
                    files[source.file_path].passed_on.add(target.id)
            if target.kind == NodeKind.FILE:
                file.taken.update(*(_taken(item, file.exports) for item in _imports(source) if item["source"] == said))
    return files


def _symbols(files: Iterable[_File], names: Collection[str] | None = None) -> set[str]:
    return {symbol for file in files for name, symbols in file.exports.items() if names is None or name in names for symbol in symbols}


def _is_alias(name: str, specifiers: Collection[str]) -> bool:
    """``@``, ``@/*`` or ``^@shop/(.*)$`` for ``import "@/cart"``."""
    start = _REGEX.split(name.replace("\\/", "/").lstrip("^"), maxsplit=1)[0].rstrip("/")
    return bool(start) and any(s == start or s.startswith(f"{start}/") for s in specifiers)


def _meant(one: Handed, files: Mapping[str, _File]) -> tuple[list[str], bool, list[str]]:
    """The files that a text means from the first base where it means any, whether it is the path of one file, and the globs that it is."""
    text = one.text.removeprefix("file://")
    for base in one.bases:
        path = posixpath.normpath(posixpath.join(base, text))
        if path.startswith(("..", "/")) or path == ".":
            continue
        if path in files:  # also one in a folder ``[id]``, which looks like a glob
            return [path], True, []
        if _GLOB.search(text):
            if found := _matching(globs := _compiled(path), files):
                return found, False, globs
            continue
        below = f"{path}/"
        if found := [file for file in files if file.startswith(below)]:
            return ([] if one.by.startswith(below) else found), False, []  # the project itself, or a folder of it
        if ("/" in text or "." in text) and (found := _matching(with_endings(literal(path)), files)):
            return found, True, []
    return [], False, []


def _compiled(glob: str) -> list[str]:
    """``src/jobs/*.js`` stands for the sources of these files, too."""
    return with_endings(glob) if glob.endswith((".js", ".mjs", ".cjs")) else [glob]


def _matching(globs: Iterable[str], files: Iterable[str]) -> list[str]:
    return list(_each_matching(globs, files))


def _each_matching(globs: Iterable[str], files: Iterable[str]) -> Iterator[str]:
    tests = [(fixed_start(glob), Glob(glob)) for glob in globs]
    return (file for file in files if any(file.startswith(start) and glob.matches(file) for start, glob in tests))
