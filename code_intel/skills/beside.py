"""Which places in files that the graph does not read may use a symbol: settings, scripts, pages, and programs in other languages.

Many lines there that have the word mean something else: the shell's ``set -e``, the key ``test:``, a path. What tells is how the word stands
on the line. A line is one that may use the symbol unless its form shows another meaning: who runs a function by its name from a script,
``nox -s lint``, ``gulp styles``, has a form of its own for it, and nobody knows them all. So a sentence is told as well: it has no form.
"""

from __future__ import annotations

import os
import re
from collections.abc import Collection, Iterable
from pathlib import PurePosixPath
from typing import NamedTuple

from code_intel.constants import NodeKind
from code_intel.skills.source import Match, is_commented, is_in_a_text, names_itself, runs_as_text
from pipeline.doc_paths import is_docs

#: Files in which a name alone is enough, as in the symbol's own language: pages and templates, and programs in languages that can call others.
_BY_NAME_ALONE = frozenset(
    {".html", ".htm", ".xhtml", ".tmpl", ".tpl", ".gotmpl", ".gohtml", ".j2", ".jinja", ".jinja2", ".ejs", ".hbs", ".handlebars", ".erb"}
    | {".njk", ".liquid", ".mustache", ".twig", ".astro", ".mdx", ".cshtml", ".razor", ".jsp", ".ftl", ".vm", ".pug", ".haml", ".slim"}
    | {".kt", ".kts", ".scala", ".groovy", ".gradle", ".clj", ".swift", ".m", ".mm", ".pyx", ".pxd", ".pxi", ".ipynb", ".r", ".R", ".jl"}
    | {".rb", ".php", ".lua", ".cs", ".vb", ".fs", ".dart", ".zig", ".nim", ".cu", ".y", ".l", ".sql", ".graphql"}
)
_ASSEMBLER = frozenset({".s", ".S", ".asm"})  # it reaches also what no other file outside a Go package can
#: Where the lines are the shell's; also in a file without an ending that says so, in the recipes of a Makefile, and in YAML below ``run:``.
_OF_THE_SHELL = frozenset((".sh", ".bash", ".zsh", ".ksh", ".fish", ".bat", ".cmd", ".ps1"))
_YAML = frozenset((".yml", ".yaml"))

#: What stands before a word that is all of a value: ``x: name``, ``x = "name"``, ``- name``, ``[a, name``, a line with one text, and
#: ``"$ref": "#/$defs/name"``. With its quote.
_VALUE_BEFORE = re.compile(
    r"""(?::\s+|:(?=["'`])|(?<![=!<>])=\s*|^\s*-\s+|[\[,]\s*|^\s*(?=["'`]))(["'`]?)(?:[^\s"'`]*\#/(?:[^\s"'`]*/)?)?$"""
)
_VALUE_AFTER = re.compile(r"\s*(?:[,;\]})]|\s#|$)")  # without quotes; with them the second one ends it
_NO_TEXT = frozenset({"null", "true", "false", "yes", "no", "on", "off"})  # without quotes no settings read a name in these
#: A key begins the line, or follows a bracket or a comma; so does the head of a section, ``[name]``: in YAML that is a list.
_KEY_BEFORE = re.compile(r"""(?:^|[{,]|^\s*-\s|\bexport\s)\s*["'`]?$|(?:<[^<>]*|["'])\s(?:[\w.-]+:)?$""")
_KEY_AFTER = re.compile(r"""["'`]?\s*(?::(?![:/])|=(?![=~]))\s*["'`]?([^\s"'`,;}]*)""")
_SECTION = re.compile(r"""\s*\[+[^\[\]"',]*\]+\s*(?:#.*)?""")
#: In XML and its kin, whatever the file is called: the name of an element, and all of its text, ``<hook>name</hook>``. An attribute is a key.
_ELEMENT = re.compile(r"</?(?:[\w.-]+:)?"), re.compile(r"[\s/>]|$")
_TEXT = (re.compile(r"<[^<]*>\s*$"), re.compile(r"\s*(?:<|$)")), (re.compile(r"(?:^|>)\s*$"), re.compile(r"\s*</"))
#: A command of its own: it begins the line, or stands behind ``run:``, ``&&`` or ``;``, and has an option, ``set -e``, or it is defined there,
#: ``pay() {``. Its place alone tells nothing: so stands a name in a list, in a text and in a value, too.
_COMMAND = re.compile(r"(?:^\s*(?:@|(?:-\s+)?(?:run|script):\s+)?|(?:&&|;)\s+)$"), re.compile(r"\s+--?\w|\s*\(\s*\)\s*\{")
_GOES_ON = re.compile(r"[\\^`]\r?\n?$|<<|=\([^()]*$")
_RUNS = (  # the value behind ``run:``, and all below ``run: |``
    re.compile(r"\s*(?:-\s+)?(?:run|script):\s+"),
    re.compile(r"\s*(?:-\s+)?(?:run|script):\s*\|[-+\d]*\s*(?:#.*)?$"),
)

#: A part of a longer word, ``pre-commit``, and an option, ``--release``; but ``test-3.12`` is ``test`` for one Python, and ``${JOB:-test}`` a value.
_PART_OF_A_WORD = re.compile(r"(?:\w-|(?<![\w:-])--?)$"), re.compile(r"-[^\W\d]")
_DEFAULT = re.compile(r"\$\{\w+:?-$")
_WRITTEN = re.compile(r"(?:^|\s)[\d&]?>{1,2}\s*$")
_COMMENT_BEFORE = re.compile(r"(?:^|\s)\#|^\s*(?://\s|/\*|;)|<!--")
_AROUND = 400  # characters on each side of a word by which its form is told

_ELEMENTS = frozenset({NodeKind.FIELD, NodeKind.CLASS, NodeKind.COMPONENT})  # what an element can be: ``<rate>4</rate>``, ``<Cart/>``


class Home(NamedTuple):
    """Where a symbol is defined, in the words by which others call that: its file, its folders and its class."""

    words: frozenset[str]
    in_go: bool  # where only its own package reaches a small name. The linker sets a variable of any name: ``-X main.version=1``
    kind: str

    @classmethod
    def of(cls, path: str, qualified: str, kind: str) -> Home:
        at = PurePosixPath(path)
        around = {at.name.split(".")[0], *at.parent.parts, *qualified.split(".")[:-1]}
        return cls(frozenset(around - {"", "src", "__init__"}), at.suffix == ".go" and kind != NodeKind.CONSTANT, kind)


class _File(NamedTuple):
    """What all lines of a file share."""

    ending: str
    docs: bool
    reached: list[Home]  # those that something in this file can use
    words: frozenset[str]  # by which others call these
    one_of_them: re.Pattern[str]

    @classmethod
    def of(cls, path: str, name: str, homes: Collection[Home]) -> _File:
        ending = os.path.splitext(path)[1]
        reached = [home for home in homes if not home.in_go or name[0].isupper() or ending in _ASSEMBLER]
        words = frozenset(word for home in reached for word in home.words)
        any_word = "|".join(sorted(word for word in words if re.fullmatch(r"\w+", word))) or "(?!)"
        return cls(ending, is_docs(path), reached, words, re.compile(rf"(?<!\w)(?:{any_word})(?!\w)"))

    def says_one(self, before: str) -> bool:
        return (
            any(word in before for word in self.words) and self.one_of_them.search(before) is not None
        )  # a plain search is many times faster


def says_nothing_of(path: str) -> bool:
    """Whether :func:`by_form` tells no place in this file that the graph does not read: in docs, but for a file with an ending of docs that can
    hold commands, crontab.txt."""
    return is_docs(path) and not path.endswith(".txt")


def by_form(places: Iterable[Match], homes: Collection[Home]) -> tuple[list[Match], list[Match]]:
    """Of the ``places`` of a name in files that the graph does not read: those that may use a symbol defined at one of these ``homes``, and
    those that only have the word, for their form shows that it means something else there. Docs are neither.

    A line can have the word a hundred thousand times. So the forms that a few characters tell come first, and what stands further before the
    word is read only where they tell nothing."""
    uses, others, commands, is_ours = list[Match](), list[Match](), list[Match](), False
    files, named = dict[str, _File](), set[tuple[str, int]]()
    for place in places:
        if (file := files.get(place.path)) is None:
            file = files[place.path] = _File.of(place.path, place.name, homes)
        key = _KEY_AFTER.match(place.text, place.col + len(place.name))
        if (place.path, place.line) in named and (is_ours or key is None or not _is_home(key[1], place.name, file.words)):
            continue  # only a key can say more: that the project declares a command
        m = _near(place)
        before, after = m.text[: m.col], m.text[m.col + len(m.name) :]
        if file.docs:
            if not says_nothing_of(m.path) and runs_as_text(m) and file.says_one(before):
                uses.append(place)
            continue
        if not file.reached:
            may_be = False
        elif file.ending in _ASSEMBLER:
            may_be = not is_commented(m)
        elif file.ending in _BY_NAME_ALONE:
            may_be = True
        elif key is not None and _begins_a_key(before):
            declares = _is_home(key[1], m.name, file.words)
            is_ours |= declares
            may_be = declares or any(home.kind == NodeKind.FIELD for home in file.reached)
        elif file.ending not in _YAML and _SECTION.fullmatch(m.text):
            may_be = any(home.kind == NodeKind.FIELD for home in file.reached)
        elif _begins_an_element(before, after):
            may_be = any(home.kind in _ELEMENTS for home in file.reached)
        elif before.endswith("/") and after[:1] in ("/", ".", "@"):  # a folder or a file of the name, an action of a workflow
            may_be = False
        elif _is_a_part(before, after):
            may_be = after.startswith("(") or file.says_one(before)
        elif _names_all_of_a_value(m.name, before, after):
            may_be = True
        elif _is_a_command(m, before, after, file.ending):
            commands.append(place)
            continue
        else:
            may_be = after.startswith("(") or not _means_another(m, before, file.ending) or file.says_one(before)
        (uses if may_be else others).append(place)
        if may_be:
            named.add((place.path, place.line))
    (uses if is_ours else others).extend(commands)
    return uses, others


def _begins_a_key(before: str) -> bool:
    """The last characters tell it but in a long tag, ``<cart id="1" rate=``."""
    return (_KEY_BEFORE.search(before, max(len(before) - 20, 0)) or _KEY_BEFORE.search(before)) is not None


def _begins_an_element(before: str, after: str) -> bool:
    at = before.rfind("<")
    return (
        at != -1 and before[at - 1 : at] != "<" and _ELEMENT[0].fullmatch(before, at) is not None and _ELEMENT[1].match(after) is not None
    )


def _near(m: Match) -> Match:
    """The place with what stands around it: a line can be as long as a file, and have the word thousands of times."""
    if len(m.text) <= 2 * _AROUND:
        return m
    first = max(m.col - _AROUND, 0)
    cut = ("…" if first else "") + (
        '"' if first and is_in_a_text(m.text, first) else ""
    )  # no beginning of a line, and the text that is open
    return m.__class__(m.path, m.line, m.col - first + len(cut), cut + m.text[first : m.col + len(m.name) + _AROUND], m.name, m.above)


def _is_a_part(before: str, after: str) -> bool:
    """Of a longer word, of an option, or the end of a path: but in ``"#/$defs/name"`` it is all of a value."""
    if before.endswith("/") and "#/" not in before:
        return True
    is_part = _PART_OF_A_WORD[0].search(before, max(len(before) - 3, 0)) or _PART_OF_A_WORD[1].match(after)
    return is_part is not None and _DEFAULT.search(before) is None


def _means_another(m: Match, before: str, ending: str) -> bool:
    """Whether the form shows that the word is no name of a function here: an address, a file that is written, a value that is no text, a comment."""
    if _DEFAULT.search(before):
        return False
    if before.endswith("/") or (ending in _OF_THE_SHELL and _WRITTEN.search(before)):
        return True
    if m.name.lower() in _NO_TEXT and _VALUE_BEFORE.search(before):
        return True
    return any(not (is_in_a_text(m.text, mark.end()) or before.count("'", 0, mark.end()) % 2) for mark in _COMMENT_BEFORE.finditer(before))


def _is_a_command(m: Match, before: str, after: str, ending: str) -> bool:
    """Whether the word is a command of the shell there, ``set -e``, ``cd till && pay --now``. Where something above may still be open, a
    line, a text or a list, and in YAML in another text than one below ``run: |``, it is a word like the others."""
    if not _stands_between(before, after, _COMMAND) or _GOES_ON.search(m.above) or is_in_a_text(m.text, m.col):
        return False
    if any(m.above.count(quote) % 2 for quote in "\"'"):
        return False
    if ending not in _YAML:
        is_make = ending == ".mk" or PurePosixPath(m.path).name in ("Makefile", "makefile", "GNUmakefile")
        return m.text.startswith("\t") if is_make else ending in _OF_THE_SHELL or (ending == "" and m.above.startswith("#!"))
    if _RUNS[0].match(before):
        return True
    indent = m.col
    for line in reversed(m.above.split("\n")):
        if line.strip() and (at := len(line) - len(line.lstrip())) < indent:
            if _RUNS[1].match(line):
                return True
            indent = at
    return False


def _stands_between(before: str, after: str, form: tuple[re.Pattern[str], re.Pattern[str]]) -> bool:
    return form[0].search(before) is not None and form[1].match(after) is not None


def _names_all_of_a_value(name: str, before: str, after: str) -> bool:
    if any(_stands_between(before, after, form) for form in _TEXT):
        return True
    found = _VALUE_BEFORE.search(before)
    if found is None or not after.startswith(found[1]):
        return False
    return found[1] != "" or (_VALUE_AFTER.match(after) is not None and name.lower() not in _NO_TEXT)


def _is_home(value: str, name: str, words: Collection[str]) -> bool:
    """Whether the value of the key ``name`` is the symbol, or its file: ``nightly = "jobs:nightly"``, ``"nightly": "./jobs.js"``. So the
    project declares a command of that name."""
    if names_itself(value, name) and value != name:
        return any(word in words for word in re.findall(r"\w+", value.removesuffix(name)))
    return ("/" in value or "." in value) and PurePosixPath(value).name.split(".")[0] in words
