"""Whether a text is the title of a test: the first argument of a function by which a test runner names a case or a block of them.

Which functions these are, the runners' own pages say (`code_intel.advanced.js_runner.NAMED`). Whose word stands there is followed to its end:
through imports, ``require``, a file of the project that hands it on, and fixtures, ``export const test = base.extend({...})``. It is a runner's
only where that end is the runner's own module, or no file says where the word is from, as with ``describe`` in jest. A function that the project
has under such a word may look the text up, and of what comes from elsewhere nobody here knows what it does."""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.advanced.js_runner import NAMING, named_by
from code_intel.mcp.code import _tree
from code_intel.skills.source import STANDS_FIRST, Match
from pipeline.frameworks.tsast import ModuleInfo, as_call, const_values, module_info, txt
from pipeline.languages.of_file import as_file_says, suffix
from pipeline.source import read_source
from pipeline.ts_parser import language_of
from pipeline.ts_scopes import binder, block_names, var_names

if TYPE_CHECKING:
    from tree_sitter import Node

_TEXTS = ("string", "template_string")
_MEMBER, _NEAR = re.compile(r"\.\s*([\w$]+)\s*(?:<[^<>()]*>)?$"), 80  # ``shop.get<Cart>``, and how far before the bracket it is looked for
_KEPT = 8  # files: the texts come file by file, and many tests take their words from the same one


class Titles:
    """Of the files under ``root``, for one question. ``leads_to``: by what a file writes in an import, and the name of what it gets there, the
    file of the project that has it, as far as the graph knows it; with ``""`` for the name, the file that the import means."""

    def __init__(
        self,
        root: Path,
        leads_to: Callable[[str], Mapping[tuple[str, str], str]],
        *,
        read: Callable[[str], tuple[Node, ModuleInfo] | None] | None = None,
    ) -> None:
        self._read = functools.lru_cache(maxsize=_KEPT)(read or functools.partial(_read, root))
        self._leads_to = functools.cache(leads_to)
        self._known: dict[tuple[str, str, bool, tuple[str, ...]], bool] = {}

    def is_title(self, path: str, m: Match) -> bool:
        """Whether the text around the match is one."""
        if m.col < _first_title(m.text):
            return False
        read = self._read(path)
        at = (m.line - 1, len(m.text[: m.col].encode()))
        text = read[0].descendant_for_point_range(at, at) if read is not None else None
        while text is not None and text.type not in _TEXTS:
            text = text.parent
        given = text.parent if text is not None else None
        call = as_call(given.parent) if given is not None and given.type == "arguments" else None
        if call is None or call.args[0] != text:
            return False
        return self._is_runner(path, call.callee)

    def is_test_callback(self, path: str, function: Node) -> bool:
        """Whether this function is passed directly to a test runner."""
        given = function.parent
        call = as_call(given.parent) if given is not None and given.type == "arguments" else None
        return call is not None and self._is_runner(path, call.callee)

    def _is_runner(self, path: str, callee: Node | None) -> bool:
        word, members = _word_of(callee)
        return word is not None and binder(word, txt(word)) is None and self._names_tests(path, txt(word), members)

    def _names_tests(self, path: str, name: str, members: tuple[str, ...], *, exported: bool = False) -> bool:
        """Whether a name at the top of this file, or one that it exports, is such a function with these members behind it."""
        asked = path, name, exported, members
        if asked not in self._known:
            self._known[asked] = False  # for who comes here again on the way: two files, or two names, can hand on to each other
            read = self._read(path)
            self._known[asked] = read is not None and (self._gives if exported else self._has)(path, *read, name, members)
        return self._known[asked]

    def _has(self, path: str, root: Node, info: ModuleInfo, name: str, members: tuple[str, ...]) -> bool:
        if (binding := info.bindings.get(name)) is not None:
            return self._gets(path, binding.module, binding.imported, members)
        value = const_values(root).get(name)
        while (call := as_call(value)) is not None and call.method == "extend":
            value = call.receiver
        if value is not None and value.type == "identifier":
            return self._names_tests(path, txt(value), members)
        return name not in _own_names(root) and named_by(name, members)

    def _gives(self, path: str, root: Node, info: ModuleInfo, exported: str, members: tuple[str, ...]) -> bool:
        if exported == "*":
            return bool(members) and self._names_tests(path, members[0], members[1:], exported=True)
        local = info.default_export if exported == "default" else info.named_exports.get(exported)
        if local is not None:
            return self._names_tests(path, local, members)
        if exported == "default" or exported in _own_names(root):  # its own goes before what it hands on (ECMA-262, 16.2.1.7.2.2)
            return False
        return any(self._gets(path, module, exported, members) for module in info.hands_on)

    def _gets(self, path: str, module: str, exported: str, members: tuple[str, ...]) -> bool:
        """The same of what the file gets by this name from there."""
        of_the_project = self._leads_to(path)
        if (made_in := of_the_project.get((module, exported))) is not None:  # however many files hand it on
            return self._names_tests(made_in, exported, members)
        if (target := of_the_project.get((module, ""))) is not None:
            return self._names_tests(target, exported, members, exported=True)
        if exported == "*":
            return bool(members) and named_by(members[0], members[1:], module)
        return named_by(exported, members, module)


@functools.lru_cache(maxsize=1)  # the matches come line by line
def _first_title(line: str) -> int:
    """Where the first text of a line begins that can be a title. None behind ``.get(``: no test runner has a member of that name."""
    for text in STANDS_FIRST.finditer(line):
        member = _MEMBER.search(line, max(0, text.start() - _NEAR), text.start())
        if member is None or member.group(1) in NAMING:
            return text.end()
    return len(line) + 1


def _read(root: Path, path: str) -> tuple[Node, ModuleInfo] | None:
    """The tree of a file, and what it imports and exports. None where the grammar does not read all of it: a name can be made in that part."""
    ending = suffix(as_file_says(root, path))
    try:
        tree = _tree(read_source(root / path, fresh=True), ending)
    except OSError:
        return None
    return (tree, module_info(tree, language_of(ending))) if tree is not None and not tree.has_error else None


def _own_names(root: Node) -> set[str]:
    """What a file makes at its top, in each way that there is."""
    names = block_names(root) | var_names(root)
    for statement in root.named_children:
        match statement.type:
            case "ambient_declaration":  # declare function it(name: string): void
                names |= block_names(statement) | {txt(each.child_by_field_name("name")) for each in statement.named_children}
            case "import_alias":  # import it = shop.it
                names.add(txt(statement.named_children[0]))
            case "import_statement":  # import it = require("./it")
                names |= {txt(each.named_children[0]) for each in statement.named_children if each.type == "import_require_clause"}
    return names


def _word_of(callee: Node | None) -> tuple[Node | None, tuple[str, ...]]:
    """``it.each(table)`` -> ``it`` and its members, ``each()``: with the brackets where that is called before."""
    members, called = tuple[str, ...](), ""
    while callee is not None and callee.type in ("member_expression", "call_expression"):
        if callee.type == "call_expression":
            callee, called = callee.child_by_field_name("function"), "()"
        else:
            members = (txt(callee.child_by_field_name("property")) + called, *members)
            callee, called = callee.child_by_field_name("object"), ""
    return (callee if callee is not None and callee.type == "identifier" and not called else None), members
