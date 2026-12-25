"""Which places in files that the graph does not read may use a symbol: settings, scripts, pages, and programs in other languages.

Most lines there that have the word mean something else: the shell's ``set -e``, the key ``test:``, a sentence. What tells is how the word
stands on the line. A line is one that may use the symbol unless its form shows another meaning: who runs a function by its name from a script,
``nox -s lint``, ``gulp styles``, has a form of its own for it, and nobody knows them all.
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
#: Where a line that is one word is a command, and elsewhere a value: scripts, files without an ending, Makefile or a hook of git, and YAML,
#: where a value follows ``key:`` or ``-``, and such a line belongs to a text of several, mostly a script: ``done``.
_OF_COMMANDS = frozenset({"", ".sh", ".bash", ".zsh", ".ksh", ".fish", ".bat", ".cmd", ".ps1", ".mk", ".cmake", ".yml", ".yaml"})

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
#: The first word of a command: of the line, behind the five times of a crontab, behind ``&&``, ``|`` or ``$(``, and behind what runs one.
_COMMAND_BEFORE = re.compile(
    r"(?:^\s*(?:[@$-]\s*)?|^\s*(?:[\d*/,-]+\s+){5}|(?:&&|[|;(`])\s*|\b(?:run|exec|script|command|entrypoint|npx|uvx|RUN|CMD):?\s+)$"
)

#: A part of a longer word or of an option, ``pre-commit``, ``--release``; and what belongs to something else by the word before it,
#: ``matrix.version``, ``other:pay``: that can be a method or a field, for an object has any name.
_PART_OF_A_WORD = re.compile(r"(?:\w-|(?<![\w-])--?)$"), re.compile(r"-\w")
_OF_ANOTHER = re.compile(r"[\w)\]}][.:]{1,2}$")
_COMMENT_BEFORE = re.compile(r"(?:^|\s)(?:\#|//|/\*)|^\s*;|<!--")
#: What a sentence can begin behind: the mark of a list, and a key.
_LEADS_IN = re.compile(r"^\s*(?:[-*]\s+)?(?:[\"']?[\w.$-]+[\"']?\s*(?::\s|=(?!=)))?\s*")
_RUNS = re.compile(r"\b(?:run|script|command|cmd|exec|entrypoint|args|RUN|CMD|ENTRYPOINT)\b[\"']?\s*[:=]?\s*[|>]?-?\s*[\"']?$")
#: An option, a path, a variable, one command behind another: no sentence has these.
_OF_A_COMMAND = re.compile(r"(?:^|\s)(?:--?\w|\.{0,2}/\w|\$|\w+=)|&&|\|\||\$[({]")
_AROUND = 400  # characters on each side of a word by which its form is told
_ENDS_A_PART = re.compile(r"[\w)\"'][.,!?:;…](?:\s|$)")

_ELEMENTS = frozenset({NodeKind.FIELD, NodeKind.CLASS, NodeKind.COMPONENT})  # what an element can be: ``<rate>4</rate>``, ``<Cart/>``


class Home(NamedTuple):
    """Where a symbol is defined, in the words by which others call that: its file, its folder and its class."""

    words: frozenset[str]
    in_go: bool  # where only its own package reaches a small name. The linker sets a variable of any name: ``-X main.version=1``
    kind: str

    @classmethod
    def of(cls, path: str, qualified: str, kind: str) -> Home:
        at = PurePosixPath(path)
        around = {at.name.split(".")[0], at.parent.name, *qualified.split(".")[:-1]}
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
        elif ending in _ASSEMBLER:
            may_be = not is_commented(m)
        elif ending in _BY_NAME_ALONE:
            may_be = True
        elif (key := _KEY_AFTER.match(after) if _KEY_BEFORE.search(before) else None) or _SECTION.fullmatch(m.text):
            declares = key is not None and _is_home(key[1], m.name, words)
            is_ours |= declares
            may_be = declares or any(home.kind == NodeKind.FIELD for home in reached)
        elif _stands_between(before, after, _ELEMENT):
            may_be = any(home.kind in _ELEMENTS for home in reached)
        elif before.endswith("/") and after[:1] in ("/", ".", "@"):  # a folder or a file of the name, an action of a workflow
            may_be = False
        elif _names_all_of_a_value(m.name, before, after) or (ending not in _OF_COMMANDS and not (before + after).strip()):
            may_be = True
        elif _COMMAND_BEFORE.search(before) and not (after.startswith("(") and ending not in _OF_COMMANDS):
            commands.append(place)
            continue
        else:
            belongs = any(home.kind in (NodeKind.METHOD, NodeKind.FIELD) for home in reached)
            may_be = behind_home or after.startswith("(") or not _means_another(m, before, after, ending, belongs)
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
    return m.__class__(m.path, m.line, m.col - first + len(cut), cut + m.text[first : m.col + len(m.name) + _AROUND], m.name)


def _means_another(m: Match, before: str, after: str, ending: str, belongs: bool) -> bool:
    """Whether the form shows that the word is no name of a function here. ``belongs``: it can be a member of an object."""
    if before.endswith("/") or before.rstrip().endswith(">") or _PART_OF_A_WORD[0].search(before) or _PART_OF_A_WORD[1].match(after):
        return True  # an address, a file that is written, another word
    if (_OF_ANOTHER.search(before) and not belongs) or (m.name.lower() in _NO_TEXT and _VALUE_BEFORE.search(before)):
        return True
    return _COMMENT_BEFORE.search(before) is not None or _is_in_a_sentence(m, before, ending)


def _is_in_a_sentence(m: Match, before: str, ending: str) -> bool:
    """A sentence has several words, and begins with a large letter, has a comma or a full stop, or is long. Outside of quotes a script has
    commands, and so has what follows ``run:``."""
    quote = next((q for q in "\"'`" if (at := before.rfind(q)) != -1 and before.count(q) % 2 and not before[at - 1 : at].isalnum()), "")
    lead = _LEADS_IN.match(m.text)
    begin = before.rfind(quote) + 1 if quote else lead.end() if lead is not None else 0
    if ">" in before[begin:] and "<" in before:  # the text of an element
        begin = before.rfind(">") + 1
    if (not quote and ending in _OF_COMMANDS and ending not in (".yml", ".yaml")) or _RUNS.search(m.text[:begin]):
        return False
    end = m.text.find(quote, m.col) if quote else m.text.find("<", m.col)
    said = m.text[begin : end if end != -1 else len(m.text)].strip()
    words = said.split()
    if len(words) < 2 or _OF_A_COMMAND.search(said):
        return False
    return said[0].isupper() or (len(words) > 2 and _ENDS_A_PART.search(said) is not None) or len(words) > 3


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
