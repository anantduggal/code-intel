"""What something outside of the source files may use of TypeScript and JavaScript, though no code says so: at most possibly dead.

A file is loaded by code of the project, or by a framework by its place (a page, a layout, a route module with its ``load`` or ``GET``), by a
tool by its settings, by a user of the package by its entry. Which places these are, each framework says for itself and changes from one
version to the next, so nothing here lists them. What the code says is this: a file to which none of its imports leads is loaded by something
else, or by nothing; and so is one whose default export nobody takes, though another file may import a name of it. All that such a file exports may be
in use. In a file that the code does load, an export that nobody takes is not.

And a page of Astro, MDX or HTML is no source file here, and one of Vue or Svelte can show what it does not import: a name that stands in one
may be a use.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node
from pipeline import repo_files
from pipeline.ts_import_resolver import NAMED
from pipeline.ts_parser import GIVES_DEFAULT, NAMED_TOO

_PAGES = (".vue", ".svelte", ".astro", ".mdx", ".html")
# What a page of Astro, MDX or HTML imports is not looked at here, and an import by a computed path names no file.
_IN = "in another TypeScript, JavaScript, Vue or Svelte file"
_MOST = 1_000_000  # bytes: a larger page is one that a program wrote
_NAME = re.compile(r"(\.?)(?<![\w$])([A-Za-z_$][\w$]*)")
_CODE_OF_HTML = re.compile(r"<script\b[^>]*>(.*?)</script>|\son\w+\s*=\s*(\"[^\"]*\"|'[^']*')", re.IGNORECASE | re.DOTALL)


def offered_to_others(graph: KnowledgeGraph, mounts: Iterable[str] = ()) -> tuple[dict[str, str], dict[str, str]]:
    """Symbol id -> why something outside may have it: those of the files whose code no import names, and the others. An import of types alone
    and a test take nothing. *mounts*: what the graph puts before the paths of a second repository. What an import leads to is said without it."""
    files = {n.file_path: n for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
    symbols: dict[str, list[Node]] = defaultdict(list)
    for node in graph.iter_nodes():
        if node.kind == NodeKind.METHOD:  # comes with its class
            continue
        if (node.metadata or {}).get("exported") and "default_export" in (node.metadata or {}):
            symbols[node.file_path].append(node)
    imported, default_taken, taken_whole = set[str](), set[str](), set[str]()
    passed_on: dict[str, set[str]] = defaultdict(set)  # file -> the symbols and, of an ``export *``, the files
    records = {path: _records(node) for path, node in files.items()}
    around = tuple(mount for mount in mounts if mount)
    for edge in graph.get_edges(edge_type=EdgeType.IMPORTS):
        source, target = edge.source_id.split(":", 1)[0], edge.target_id.split(":", 1)[0]
        if source not in files or target not in files or source == target or files[source].is_test:
            continue
        record = records[source].get(target.removeprefix(next((mount for mount in around if source.startswith(mount)), "")))
        if record is not None and record.is_type_only:
            continue
        if record is None and (edge.metadata or {}).get("import_style") == NAMED:
            continue  # another file passes it on, and what that says of this one counts: ``export type { Env }`` loads nothing
        imported.add(target)
        if record is None:
            continue  # the link says that the file is loaded, and not what is taken from it
        if record.takes_default:
            default_taken.add(target)
        if record.takes_it_whole:
            taken_whole.add(target)
        if (edge.metadata or {}).get("reexport"):
            if record.passes_all_on or not edge.target_id.endswith(f":{NodeKind.FILE}"):
                passed_on[source].add(edge.target_id)
            if record.takes_default:
                passed_on[source].update(s.id for s in symbols[target] if (s.metadata or {}).get("default_export"))

    def named_exports(path: str) -> Iterable[str]:
        return (s.id for s in symbols[path] if not (s.metadata or {}).get("default_export") or (s.metadata or {}).get(NAMED_TOO))

    members = _Members(graph)
    alone: dict[str, str] = {}
    offered: dict[str, str] = {}
    for path, node in files.items():
        if path not in imported:
            seen = f"outside of tests no import of its code {_IN} names {path}, as far as is known"
            why = f"{seen}: a framework, a tool, a page or a computed path may load it"
            alone.update(dict.fromkeys((s.id for s in symbols[path]), why))
            seen = f"outside of tests no import of its code {_IN} names that file, as far as is known"
            why = f"{path} passes it on, and {seen}: something else may have it"
            offered.update({s: why for s in all_passed_on([path], passed_on, named_exports) if s not in offered})
        elif (node.metadata or {}).get(GIVES_DEFAULT) and path not in default_taken:
            seen = f"outside of tests no import of its code {_IN} takes the default export of {path}, as far as is known"
            why = f"{seen}: a framework, a tool, a page or a computed path may"
            if path in taken_whole:
                why = f"an import takes all of {path} at once (* as), and what is used of it may not be seen"
            offered.update({s.id: why for s in symbols[path]})
    for those in (alone, offered):
        for symbol, why in list(those.items()):
            for method in members.of(symbol):
                those.setdefault(method, why)
    return alone, offered


class _Members:
    """The methods that whoever has a class can call: its own and those of the classes it extends, but no private ones."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        self._own: dict[str, list[str]] = defaultdict(list)  # a class -> its methods
        self._bases: dict[str, list[str]] = defaultdict(list)
        public = set[str]()
        for node in graph.iter_nodes():
            if node.kind == NodeKind.METHOD and not (node.metadata or {}).get("private"):
                public.add(node.id)
        for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
            if edge.target_id in public:
                self._own[edge.source_id].append(edge.target_id)
        for edge in graph.get_edges(edge_type=EdgeType.EXTENDS):
            self._bases[edge.source_id].append(edge.target_id)

    def of(self, symbol: str) -> Iterator[str]:
        seen, todo = {symbol}, [symbol]
        while todo:
            one = todo.pop()
            yield from self._own.get(one, ())
            more = [base for base in self._bases.get(one, ()) if base not in seen]
            seen.update(more)
            todo += more


class _Taken:
    """What the imports of one file take from another, however each of them writes the path to it."""

    def __init__(self) -> None:
        self.is_type_only, self.takes_default, self.takes_it_whole, self.passes_all_on = True, False, False, False


def _records(file: Node) -> dict[str, _Taken]:
    """The file that an import leads to -> what is taken from it."""
    found: dict[str, _Taken] = {}
    for item in (file.metadata or {}).get("imports") or ():
        if "leads_to" not in item:
            continue
        named = item.get("specifiers") or []
        taken = found.setdefault(item["leads_to"][0], _Taken())
        types = bool(item.get("type_only")) or (bool(named) and all(s.get("type_only") for s in named))
        taken.is_type_only &= types
        if not types:
            taken.takes_default |= bool(item.get("whole") or item.get("loaded_by")) or any(
                s.get("default") or s["name"] == "default" for s in named
            )
            taken.takes_it_whole |= any(s["name"].startswith("* as ") for s in named)
            taken.passes_all_on |= bool(item.get("reexport")) and not named
    return found


def all_passed_on(paths: Iterable[str], passed_on: Mapping[str, Iterable[str]], exports_of: Callable[[str], Iterable[str]]) -> set[str]:
    """The symbols that these files export from others, through any number of files. ``passed_on``: file -> the symbols, and of an
    ``export *`` the files; ``exports_of``: what a file itself exports but its default, which ``export *`` leaves out."""
    found, seen, todo = set[str](), set(paths), list(paths)
    while todo:
        for one in passed_on.get(todo.pop(), ()):
            file = one.split(":", 1)[0]
            if not one.endswith(f":{NodeKind.FILE}"):
                found.add(one)
            elif file not in seen:
                seen.add(file)
                todo.append(file)
                found.update(exports_of(file))
    return found


def named_in_pages(symbols: Iterable[Node], roots: Iterable[tuple[str, Path]]) -> dict[str, str]:
    """Symbol id -> the page that has its name; of a method only where it is asked for, ``cart.pay``. *roots*: what the
    graph puts before the paths of each repository, and its folder."""
    wanted: dict[tuple[bool, str], list[str]] = defaultdict(list)
    for node in symbols:
        wanted[node.kind == NodeKind.METHOD, node.name.rpartition(".")[2]].append(node.id)
    found: dict[str, str] = {}
    if not wanted:
        for _, root in roots:
            repo_files.asks_nothing(root, *_PAGES)
        return found
    pages = ((mount + page, file) for mount, root in roots for page, file in repo_files.settings_ending_with(root, *_PAGES, most=_MOST))
    for page, file in pages:
        names = file.ask(_names_in_page, is_html := page.endswith(".html"))
        if not (those := [number for number, name in enumerate(names) if name in wanted]):
            continue  # so a page may move what nobody looks for
        for number, line in zip(those, file.ask(_lines_in_page, is_html, those), strict=True):
            for symbol in wanted.pop(names[number]):
                found[symbol] = f"its name stands in {page}:{line}, which may use it"
    return found


@repo_files.asks
def _names_in_page(text: str, is_html: bool) -> list[tuple[bool, str]]:
    """Each name of a page; once more, with True, where something is asked for it, ``cart.pay``."""
    return sorted(_first_lines(text, is_html))


@repo_files.asks
def _lines_in_page(text: str, is_html: bool, those: list[int]) -> list[int]:
    """The line where each of *those* names stands first, by their numbers in :func:`_names_in_page`."""
    lines = _first_lines(text, is_html)
    names = sorted(lines)
    return [lines[names[number]] for number in those]


def _first_lines(text: str, is_html: bool) -> dict[tuple[bool, str], int]:
    parts = [(m.start(1 if m[1] is not None else 2), m[1] or m[2] or "") for m in _CODE_OF_HTML.finditer(text)] if is_html else [(0, text)]
    lines: dict[tuple[bool, str], int] = {}
    line, counted = 1, 0
    for start, part in parts:
        for name in _NAME.finditer(part):
            at = start + name.start(2)
            line, counted = line + text.count("\n", counted, at), at
            for is_method in (False, True) if name[1] else (False,):
                lines.setdefault((is_method, name[2]), line)
    return lines
