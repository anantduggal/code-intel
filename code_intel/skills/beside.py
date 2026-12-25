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
from code_intel.skills.source import Match, is_in_a_text, names_itself, runs_as_text
from pipeline.doc_paths import is_docs

#: Files in which a name alone is enough, as in the symbol's own language: pages and templates, and programs in languages that can call others.
_BY_NAME_ALONE = frozenset(
    {".html", ".htm", ".xhtml", ".tmpl", ".tpl", ".gotmpl", ".gohtml", ".j2", ".jinja", ".jinja2", ".ejs", ".hbs", ".handlebars", ".erb"}
    | {".njk", ".liquid", ".mustache", ".twig", ".astro", ".mdx", ".cshtml", ".razor", ".jsp", ".ftl", ".vm", ".pug", ".haml", ".slim"}
    | {".kt", ".kts", ".scala", ".groovy", ".gradle", ".clj", ".swift", ".m", ".mm", ".pyx", ".pxd", ".pxi", ".ipynb", ".r", ".R", ".jl"}
    | {".rb", ".php", ".lua", ".cs", ".vb", ".fs", ".dart", ".zig", ".nim", ".cu", ".y", ".l", ".sql", ".graphql"}
)
_ASSEMBLER = frozenset({".s", ".S", ".asm"})  # it reaches also what no other file outside a Go package can
#: Whether each line is a command: in scripts, files without an ending, Makefile or a hook of git, and in YAML, below ``run: |``.
_LINES = frozenset(("", ".sh", ".bash", ".zsh", ".ksh", ".fish", ".bat", ".cmd", ".ps1", ".mk", ".yml", ".yaml"))

#: What stands before a word that is all of a value: ``x: name``, ``x = "name"``, ``- name``, ``[a, name``, a line with one text, and
#: ``"$ref": "#/$defs/name"``. With its quote.
_VALUE_BEFORE = re.compile(
    r"""(?::\s+|:(?=["'`])|(?<![=!<>])=\s*|^\s*-\s+|[\[,]\s*|^\s*(?=["'`]))(["'`]?)(?:[^\s"'`]*\#/(?:[^\s"'`]*/)?)?$"""
)
_VALUE_AFTER = re.compile(r"\s*(?:[,;\]})]|\s#|$)")  # without quotes; with them the second one ends it
_NO_TEXT = frozenset({"null", "true", "false", "yes", "no", "on", "off"})  # without quotes no settings read a name in these
#: A key begins the line, or follows a bracket or a comma; so does the head of a section, ``[name]``.
_KEY_BEFORE = re.compile(r"""(?:^|[{,]|^\s*-\s|\bexport\s)\s*["'`]?$|(?:<[^<>]*|["'])\s(?:[\w.-]+:)?$""")
_KEY_AFTER = re.compile(r"""["'`]?\s*(?::(?![:/])|=(?![=~]))\s*["'`]?([^\s"'`,;}]*)""")
_SECTION = re.compile(r"\s*\[+[^\[\]]*\]+\s*(?:#.*)?")
#: In XML and its kin, whatever the file is called: the name of an element, and all of its text, ``<hook>name</hook>``. An attribute is a key.
_ELEMENT = re.compile(r"(?<!<)</?(?:[\w.-]+:)?$"), re.compile(r"[\s/>]|$")
_TEXT = (re.compile(r"<[^<]*>\s*$"), re.compile(r"\s*(?:<|$)")), (re.compile(r"(?:^|>)\s*$"), re.compile(r"\s*</"))
#: What a command begins behind, beside the beginning of a line: a prompt, the five times of a crontab, ``&&``, ``;``, a pipe, ``$(``, and the
#: keys and words by which the settings of a workflow, of containers and of a Dockerfile give one.
_COMMAND_BEFORE = re.compile(
    r"(?:^\s*\$\s+|^\s*(?:[\d*/,-]+\s+){5}|(?:&&|[|;])\s+|\$\(\s*|^\s*(?:-\s+)?(?:run|script|command|entrypoint):\s+|^\s*(?:RUN|CMD|ENTRYPOINT)\s+)$"
)
_DEFINED = re.compile(r"\(\s*\)\s*\{")  # ``pay() {``, a function of the shell
_LIST_IS_OPEN = re.compile(r"=\([^()]*$")
_TEXT_IS_OPEN = re.compile(r"""(?<!<)<<-?\s*["']?(\w+)""")
_LITERAL = re.compile(r"(?:^|\s)\|[-+\d]*\s*(?:#.*)?$")  # of YAML: below it each line is one

_PART_OF_A_WORD = re.compile(r"(?:\w-|(?<![\w-])--?)$"), re.compile(r"-\w")  # or of an option: ``pre-commit``, ``--release``
_WRITTEN = re.compile(r"(?:^|\s)[\d&]?>{1,2}\s*$")
_COMMENT_BEFORE = re.compile(r"(?:^|\s)(?:\#|//|/\*)|^\s*;|<!--")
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


def by_form(places: Iterable[Match], homes: Collection[Home]) -> tuple[list[Match], list[Match]]:
    """Of the ``places`` of a name in files that the graph does not read: those that may use a symbol defined at one of these ``homes``, and
    those that only have the word, for their form shows that it means something else there. Docs are neither."""
    uses, others, commands, is_ours = list[Match](), list[Match](), list[Match](), False
    for place in places:
        m = _near(place)
        ending, before, after = os.path.splitext(m.path)[1], m.text[: m.col], m.text[m.col + len(m.name) :]
        reached = [home for home in homes if not home.in_go or m.name[0].isupper() or ending in _ASSEMBLER]
        words = {word for home in reached for word in home.words}
        behind_home = any(word in words for word in re.findall(r"\w+", before))
        if is_docs(m.path):  # but for commands in a file with an ending of docs, crontab.txt
            if m.path.endswith(".txt") and behind_home and runs_as_text(m):
                uses.append(place)
            continue
        if not reached:
            may_be = False
        elif ending in _BY_NAME_ALONE or ending in _ASSEMBLER:
            may_be = True
        elif (key := _KEY_AFTER.match(after) if _KEY_BEFORE.search(before) else None) or _SECTION.fullmatch(m.text):
            declares = key is not None and _is_home(key[1], m.name, words)
            is_ours |= declares
            may_be = declares or any(home.kind == NodeKind.FIELD for home in reached)
        elif _stands_between(before, after, _ELEMENT):
            may_be = any(home.kind in _ELEMENTS for home in reached)
        elif before.endswith("/") and after[:1] in ("/", ".", "@"):  # a folder or a file of the name, an action of a workflow
            may_be = False
        elif _names_all_of_a_value(m.name, before, after):
            may_be = True
        elif _begins_a_command(m, before, after, ending):
            commands.append(place)
            continue
        else:
            may_be = behind_home or after.startswith("(") or not _means_another(m, before, after)
        (uses if may_be else others).append(place)
    (uses if is_ours else others).extend(commands)
    return uses, others


def _near(m: Match) -> Match:
    """The place with what stands around it: a line can be as long as a file, and have the word thousands of times."""
    if len(m.text) <= 2 * _AROUND:
        return m
    first = max(m.col - _AROUND, 0)
    cut = ("…" if first else "") + (
        '"' if first and is_in_a_text(m.text, first) else ""
    )  # no beginning of a line, and the text that is open
    return m.__class__(m.path, m.line, m.col - first + len(cut), cut + m.text[first : m.col + len(m.name) + _AROUND], m.name, m.above)


def _means_another(m: Match, before: str, after: str) -> bool:
    """Whether the form shows that the word is no name of a function here: an address, a file that is written, a part of another word, a value
    that is no text, a comment."""
    if before.endswith("/") or _WRITTEN.search(before) or _PART_OF_A_WORD[0].search(before) or _PART_OF_A_WORD[1].match(after):
        return True
    if m.name.lower() in _NO_TEXT and _VALUE_BEFORE.search(before):
        return True
    return any(not (is_in_a_text(m.text, mark.end()) or before.count("'", 0, mark.end()) % 2) for mark in _COMMENT_BEFORE.finditer(before))


def _begins_a_command(m: Match, before: str, after: str, ending: str) -> bool:
    """Whether the word is the first one of a command of the shell, ``pay --now``, ``cd till && pay``, and not a call, ``pay()``."""
    if (
        (after.startswith("(") and not _DEFINED.match(after))
        or before.rfind("{{") > before.rfind("}}")
        or before.rfind("{%") > before.rfind("%}")
    ):
        return False  # in a template "|" is no pipe
    if before.strip() in ("", "@") and ending in _LINES:
        return not _goes_on(m, ending)
    return _COMMAND_BEFORE.search(before) is not None


def _goes_on(m: Match, ending: str) -> bool:
    """Whether the line belongs to what stands above it, so that its first word is one like the others: behind a backslash, in a list
    ``JOBS=(``, in a text for another program, ``<<EOF``, and in YAML where the lines are one: everywhere but below ``|``."""
    above = m.above.removesuffix("\n").removesuffix("\r")
    if above.endswith(("\\", "^", "`")) or _LIST_IS_OPEN.search(above):
        return True
    if any(re.search(rf"^\s*{text[1]}\s*$", above[text.end() :], re.M) is None for text in _TEXT_IS_OPEN.finditer(above)):
        return True
    indent, literal = m.col, ending not in (".yml", ".yaml")
    for line in reversed(above.split("\n")) if not literal else ():
        if line.strip() and (at := len(line) - len(line.lstrip())) < indent:
            indent, literal = at, literal or _LITERAL.search(line) is not None
    return not literal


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
