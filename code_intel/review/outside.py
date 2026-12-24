"""The lines outside a change that name what it changes: what a review without a graph shows the model beside the diff.

What changed comes from each language's own parser, on both sides of the changed files alone. Where it is named comes from one text
search in the files that can use it. A line is left out only when the grammar of its file says that it names the thing in a comment, or in
an import that is no use of its own: a comment too many costs a line, a lost call would make the list untrue. A name is shown with every
line, uncut, or not at all: some lines of a name that stands everywhere say nothing about who depends on the change. Those that take the
least room come first, as many as fit in; the others are told with their number of lines.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection
from dataclasses import dataclass, field
from functools import cached_property
from itertools import accumulate
from pathlib import Path

from tree_sitter import Node as SyntaxNode
from tree_sitter import Tree

from code_intel.models import Node
from code_intel.review.checks import class_id_of, is_test_path, qual_of
from code_intel.review.linemap import Diff
from code_intel.review.snapshot import working_files
from code_intel.review.sources import WORKTREE, WorkingFiles, read_blob, read_listed
from code_intel.review.touched import touched_symbols
from code_intel.review.word_search import WITHOUT_AN_ENDING, lines_naming
from pipeline.languages import code_that_can_use, runs_through_its_class
from pipeline.languages.grammars import import_statements, read_by_a_key, reads_a_key, says_a_key, syntax_tree
from pipeline.languages.of_file import as_text_says, as_written, suffix


@dataclass
class Outside:
    rows: list[str] = field(default_factory=list)  # ``- path:line: text``, one for each line; code before tests
    names: list[str] = field(default_factory=list)  # whose lines these are, all of them
    no_room: dict[str, int] = field(default_factory=dict)  # the other names, and on how many lines each stands


def lines_that_name(repo: Path, diff: Diff, room: int) -> Outside:
    """The lines at the diff's new side that name a function, a class or a type which *diff* modifies or removes, as many as *room*
    characters hold. What the diff itself shows is left out, and the line that defines the thing."""
    touched = touched_symbols(repo, diff)
    modified = [s.node for s in touched.symbols if s.change == "modified"]
    homes: defaultdict[str, set[str]] = defaultdict(set)  # name -> the endings of the files that can use what has it
    for n in [*modified, *touched.removed, *touched.unread]:
        homes[_used_by_name(n)] |= code_that_can_use(as_written(n))
    out = Outside()
    if not homes:
        return out
    found = lines_naming(repo, diff.head, sorted(homes), *(f"*{ending}" for ending in sorted(set().union(*homes.values()))))
    files = _Files(repo, diff.head)
    for name, by_path in lines_naming(repo, diff.head, sorted(homes), WITHOUT_AN_ENDING).items():
        found.setdefault(name, {}).update(by_path)
    shown = {(f.new_path, line) for f in diff.files for h in f.hunks for line in range(h.new_start, h.new_start + h.new_len)}
    places = {
        name: {(path, line) for path, lines in found.get(name, {}).items() if suffix(files.as_written(path)) in endings for line in lines}
        - shown
        for name, endings in homes.items()
    }
    for n in modified:
        if _used_by_name(n) == n.name:
            here = [line for line in found.get(n.name, {}).get(n.file_path, {}) if line >= (n.start_line or 0)]
            places[n.name].discard((n.file_path, min(here, default=0)))
    # name -> the functions in objects that have it; None: any other thing
    in_objects: defaultdict[str, list[Node | None]] = defaultdict(list)
    for n in [*modified, *touched.removed, *touched.unread]:
        in_objects[_used_by_name(n)].append(n if (n.metadata or {}).get("member") else None)
    for name, nodes in in_objects.items():
        if None in nodes:
            continue
        readers = {by for n in nodes if n is not None and n in modified for by in files.read_by_a_key(n)}
        places[name] = {at for at in places[name] if files.reads_member(*at, name) or files.says_a_key(*at, name, readers)}
        if not places[name]:
            del places[name]
    gone = {_used_by_name(n) for n in touched.removed}  # for these an import is a use: it fails
    rows = {name: {at: f"- {at[0]}:{at[1]}: {found[name][at[0]][at[1]].strip()}" for at in sorted(places[name])} for name in places}
    size = {name: sum(map(len, rows[name].values())) for name in rows}
    taken: dict[tuple[str, int], str] = {}
    for name in sorted(rows, key=lambda name: (size[name], name)):
        with_it = dict(taken)
        for at, text in rows[name].items() if not out.no_room else ():
            if not files.idle(*at, name, name in gone):
                with_it[at] = text
            if sum(map(len, with_it.values())) > room:
                break
        if out.no_room or sum(map(len, with_it.values())) > room:
            out.no_room[name] = len(places[name])
        else:
            out.names.append(name)
            taken = with_it
    out.rows = [taken[at] for at in sorted(taken, key=lambda at: (is_test_path(at[0]), at))]
    return out


def lines_in_programs(repo: Path, head: str, names: list[str], ending: str) -> dict[str, dict[str, dict[int, str]]]:
    """:func:`lines_naming` in the files without an ending whose first line says the language that has *ending*."""
    files, found = _Files(repo, head), lines_naming(repo, head, names, WITHOUT_AN_ENDING)
    return {
        name: {path: lines for path, lines in by_path.items() if suffix(files.as_written(path)) == ending}
        for name, by_path in found.items()
    }


class _Files:
    """The files of one side as their grammars read them."""

    def __init__(self, repo: Path, sha: str) -> None:
        self.repo, self.sha = repo, sha
        self._written: dict[str, str] = {}
        self.read: dict[str, tuple[bytes, list[int], Tree] | None] = {}  # the source, where each line starts, the tree

    @cached_property
    def _open_edits(self) -> WorkingFiles:
        return working_files(self.repo)

    def idle(self, path: str, line: int, name: str, removed: bool) -> bool:
        """Whether the line names *name* in comments and imports alone. Never for a file that no grammar reads as a whole. An import
        counts as a use where it gives the thing another name, and where the thing is *removed*."""
        return bool(found := self._named(path, line, name)) and all(self._idle(path, node, removed) for node in found)

    def reads_member(self, path: str, line: int, name: str) -> bool:
        """Whether the line reads *name* off an object, or its file is one that no grammar reads as a whole."""
        found = self._named(path, line, name)
        return not found or any(reads_a_key(self.as_written(path), node) for node in found)

    def says_a_key(self, path: str, line: int, name: str, readers: Collection[str]) -> bool:
        """Whether the line hands *name* as a text to one of the functions *readers*."""
        return bool(readers) and any(says_a_key(self.as_written(path), node, readers) for node in self._named(path, line, name))

    def read_by_a_key(self, n: Node) -> frozenset[str]:
        """The functions that read the object of the function *n* by a key that is handed to them."""
        root = self._root(n)
        return read_by_a_key(as_written(n), root, n.start_line or 0, n.name) if root is not None else frozenset()

    def _root(self, n: Node) -> SyntaxNode | None:
        self._named(n.file_path, 1, n.name)  # reads the file
        read = self.read.get(n.file_path)
        return read[2].root_node if read is not None else None

    def _source(self, path: str) -> bytes | None:
        return read_listed(self.repo, path, self._open_edits) if self.sha == WORKTREE else read_blob(self.repo, self.sha, path)

    def as_written(self, path: str) -> str:
        """The path with the ending of its language, for a program without one."""
        if path not in self._written:
            self._written[path] = path if suffix(path) else as_text_says(path, self._source(path) or b"")
        return self._written[path]

    def _named(self, path: str, line: int, name: str) -> list[SyntaxNode]:
        """Each place of *name* in the line, as the grammar has it."""
        if path not in self.read:
            source = self._source(path)
            tree = syntax_tree(self.as_written(path), source) if source is not None else None
            starts = [0, *accumulate(len(text) + 1 for text in (source or b"").split(b"\n"))]
            self.read[path] = (source, starts, tree) if source is not None and tree is not None else None
        read = self.read[path]
        if read is None or line >= len(read[1]):
            return []
        source, starts, tree = read
        word = re.compile(rb"(?<![\w$\x80-\xff])" + re.escape(name.encode()) + rb"(?![\w$\x80-\xff])")
        spans = [found.span() for found in word.finditer(source, starts[line - 1], starts[line])]
        return [node for span in spans if (node := tree.root_node.descendant_for_byte_range(*span)) is not None]

    def _idle(self, path: str, at: SyntaxNode, removed: bool) -> bool:
        node, imports = at, import_statements(self.as_written(path))
        while node is not None:
            if "comment" in node.type:  # every grammar calls them so: comment, line_comment, block_comment
                return True
            if node.type in imports:
                read = self.read[path]
                return not removed and read is not None and re.compile(rb"\s+as\s").match(read[0], at.end_byte) is None
            node = node.parent
        return False


def _used_by_name(n: Node) -> str:
    """The name that code uses *n* by: of a method that the language calls by itself, as a constructor, the name of its class."""
    owner = class_id_of(n)
    if owner is not None and runs_through_its_class(as_written(n), n.name):
        return qual_of(owner).rpartition(".")[2]
    return n.name
