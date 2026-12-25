"""The code of a component file, Vue's or Svelte's, as TypeScript or JavaScript.

Such a file is markup with scripts in it, and the markup has code, too: ``@click="save(1)"``, ``{{ total() }}``, ``{#if open}``, and the
components that it shows, ``<ItemRow />``. ``code_of`` writes one program of it all. A script stays as it is. The markup becomes statements with the
scopes that it has: a loop is a ``for``, what a slot hands in is the parameter of a function. So the parser and the tracer read a component like any
other file. Each line of the program is the line of the file, and ``Code.written_at`` says where in the file a place of the program is written.

Read by what the two say of their files: https://vuejs.org/api/sfc-spec.html, https://vuejs.org/api/built-in-directives.html and
https://svelte.dev/docs/svelte/svelte-files. Markup in another language (``<template lang="pug">``) is not read.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import NamedTuple

COMPONENT_EXTENSIONS = frozenset({".vue", ".svelte"})

_TAG = re.compile(rb"[A-Za-z][\w.:-]*")
_KEY = re.compile(rb"[^\s=>/{\"'\[]*(?:\[[^\]]*\][^\s=>/]*)?")
_NAME = re.compile(rb"[^\W\d][\w$]*(?:\.[^\W\d][\w$]*)*|\$[\w$]+")
_BLOCK = re.compile(rb"\{\s*(?:([#:/@])\s*(else if|\w+)|(\.\.\.))?\s*")
_ENTITY = re.compile(rb"&(?:amp|lt|gt|quot|apos|#39);")
_MEANS = {b"&amp;": b"&", b"&lt;": b"<", b"&gt;": b">", b"&quot;": b'"', b"&apos;": b"'", b"&#39;": b"'"}
_COMMA, _COLON, _IN = re.compile(rb","), re.compile(rb":"), re.compile(rb"\s+(?:in|of)\s+")
_AS, _THEN, _CATCH = (re.compile(rb"\s+" + word + rb"\s+") for word in (b"as", b"then", b"catch"))
_CLOSES = {b"(": b")", b"[": b"]", b"{": b"}", b"`": b"`"}
_STRING = re.compile(rb"""(["'])(?:\\[\s\S]|(?!\1)[^\\\n])*\1?""")
_REGEX = re.compile(rb"/(?:\\.|\[(?:\\.|[^\]\\\n])*\]|[^/\\\[\n])+/\w*")
_WORD = re.compile(rb"[\w$\x80-\xff]+")
_HEADS = frozenset({b"if", b"while", b"for", b"with"})  # ``if (open) /x/.test(y)``: no value ends with this bracket
_BLOCKS = frozenset({b"else", b"do", b"try", b"finally", b"=>", b";", b"{", b"}"})  # a brace behind one of these opens a block
_BEFORE_A_VALUE = _HEADS | frozenset(b"await case delete do else finally in instanceof new of return throw try typeof void yield".split())
_VOID = frozenset(b"area base br col embed hr img input link meta source track wbr".split())
# What a tag without a dash and a capital letter is in Vue: an element, never a component of the script (``isHTMLTag``, ``isSVGTag``).
_ELEMENTS = frozenset(
    b"""a abbr address animate area article aside audio b base bdi bdo blockquote body br button canvas caption circle cite clippath code col colgroup
    data datalist dd defs del desc details dfn dialog div dl dt ellipse em embed fieldset figcaption figure filter footer foreignobject form g h1 h2 h3
    h4 h5 h6 head header hgroup hr html i iframe image img input ins kbd label legend li line lineargradient link main map marker mask math menu
    meta meter nav noscript object ol optgroup option output p param path pattern picture polygon polyline pre progress q radialgradient rect rp rt
    ruby s samp script search section select set slot small source span stop strong style sub summary sup svg switch symbol table tbody td template
    text textarea textpath tfoot th thead time title tr track tspan u ul use var video view wbr component""".split()
)


class Piece(NamedTuple):
    """Where a part of the program was taken from, as it is."""

    begins: int  # in the program
    written: int  # in the file
    length: int


@dataclass
class Code:
    file: bytes
    source: bytes  # the program
    language: str  # ts, tsx or js
    shown: frozenset[int]  # where the name of a component begins that the markup shows
    pieces: list[Piece]
    lines: list[int]  # where the lines of the file begin
    markup: tuple[int, int] = (0, 0)  # from where to where the program is that of Vue's markup

    def written_at(self, place: int) -> tuple[int, int]:
        """Line and column in the file, both from 0, of a place of the program."""
        piece = self.pieces[max(0, bisect.bisect_right(self.pieces, place, key=lambda piece: piece.begins) - 1)]
        at = piece.written + min(max(0, place - piece.begins), piece.length)
        line = bisect.bisect_right(self.lines, at) - 1
        return line, at - self.lines[line]


def code_of(path: str, source: bytes) -> Code | None:
    """The program of a component file; None for any other file."""
    suffix = PurePosixPath(path).suffix
    if suffix not in COMPONENT_EXTENSIONS:
        return None
    page = _Svelte(source) if suffix == ".svelte" else _Vue(source)
    page.read()
    page.go_to(len(source))
    pieces = page.pieces or [Piece(0, 0, 0)]
    return Code(source, bytes(page.out), page.language, frozenset(page.shown), pieces, page.lines, page.marked)


def markup_lines(file: bytes, program: bytes) -> set[int]:
    """The lines of a component file, from 1, that hold markup and nothing of the program: no blank ones and no comments."""
    shown = re.sub(rb"<!--.*?-->", lambda comment: re.sub(rb"[^\n]", b" ", comment[0]), file, flags=re.DOTALL)
    return {n for n, (a, b) in enumerate(zip(shown.split(b"\n"), program.split(b"\n"), strict=True), 1) if a.strip() and not b.strip()}


class _Bracket(NamedTuple):
    """One that is open."""

    closes: bytes
    is_value: bool  # whether a value ends with it: not with that of a block, nor with that of ``if (open)``


def _is_value(sign: bytes, value: bool, before: bytes) -> bool:
    """Whether what this bracket holds is a value, by what stands before it."""
    return not (value or before in _BLOCKS) if sign == b"{" else not (sign == b"(" and before in _HEADS)


class _Attribute(NamedTuple):
    key: bytes
    at: int  # where the key begins
    start: int  # the value, without quotes
    end: int


@dataclass
class _Open:
    """An element or a block that is open, and what closes the scopes it has."""

    name: bytes
    closes: bytes = b""


@dataclass
class _Page:
    source: bytes
    out: bytearray = field(default_factory=bytearray)
    language: str = "js"
    shown: set[int] = field(default_factory=set)
    pieces: list[Piece] = field(default_factory=list)
    open: list[_Open] = field(default_factory=list)
    line: int = 0  # the line of the program that is written now
    marked: tuple[int, int] = (0, 0)

    def __post_init__(self) -> None:
        self.lines = [0, *(m.end() for m in re.finditer(rb"\n", self.source))]

    def read(self) -> None:
        raise NotImplementedError

    # -- writing the program -------------------------------------------------------------------------------------------

    def go_to(self, at: int) -> None:
        """What comes next stands on the line of that place."""
        line = bisect.bisect_right(self.lines, at) - 1
        if line > self.line:
            self.out += b"\n" * (line - self.line)
            self.line = line

    def say(self, text: bytes) -> None:
        self.out += text

    def copy(self, start: int, end: int) -> None:
        self.go_to(start)
        while start < end:
            entity = _ENTITY.search(self.source, start, end)
            stop = entity.start() if entity is not None else end
            self.pieces.append(Piece(len(self.out), start, stop - start))
            self.out += self.source[start:stop]
            self.line += self.source.count(b"\n", start, stop)
            if entity is not None:
                self.say(_MEANS[entity[0]])
            start = entity.end() if entity is not None else end

    def script(self, start: int, end: int, attributes: dict[bytes, _Attribute]) -> None:
        language = self.text(attributes.get(b"lang"))
        if language in (b"ts", b"tsx", b"typescript"):
            self.language = "tsx" if language == b"tsx" else "ts"
        if (elsewhere := attributes.get(b"src")) is not None:  # ``<script src="./shop.ts">``
            self.go_to(elsewhere.start)
            self.say(b'import "')
            self.copy(elsewhere.start, elsewhere.end)
            self.say(b'";')
        for begins, stops in self.said(start, end):
            self.go_to(begins)
            self.pieces.append(Piece(len(self.out), begins, stops - begins))
            self.out += self.source[begins:stops]
            self.line += self.source.count(b"\n", begins, stops)
        self.say(b";")

    def said(self, start: int, end: int) -> list[tuple[int, int]]:
        """The parts of a script that the program has: all of it."""
        return [(start, end)]

    def value(self, start: int, end: int) -> None:
        """An expression, as a statement of its own."""
        if self.source[start:end].strip():
            self.go_to(start)
            self.say(b";(")
            self.copy(start, end)
            self.say(b");")

    def show(self, start: int, end: int, name: bytes) -> None:
        """A component that the markup shows, by its name."""
        self.go_to(start)
        self.say(b";")
        self.shown.add(len(self.out))
        self.pieces.append(Piece(len(self.out), start, end - start))
        self.say(name + b";")

    def loop(self, item: tuple[int, int], items: tuple[int, int]) -> bytes:
        """``for (const item of items) {``, with the names that are given beside the item. What closes it."""
        parts = self.parts(*item)
        written = (
            bool(parts) and len(list(self.parts(*parts[0], by=_COLON))) > 1
        )  # ``(item: Item)``: the type counts, not that of the items
        self.go_to(min(item[0], items[0]))
        if parts and not written:
            self.say(b"for (const ")
            self.flat(*parts[0])
            self.say(b" of (")
            self.flat(*items)
            self.say(b")) {")
            parts = parts[1:]
        else:
            self.say(b"{(")
            self.flat(*items)
            self.say(b");")
        if not parts:
            return b"}"
        self.given(parts, flat=True)
        return b"})();}"

    def given(self, names: list[tuple[int, int]], *, flat: bool = False) -> None:
        """Names that the markup gives, as the parameters of a function."""
        self.say(b"((")
        for start, end in names:
            (self.flat if flat else self.copy)(start, end)
            self.say(b", ")
        self.say(b") => {")

    def flat(self, start: int, end: int) -> None:
        """A copy on the line that is written now, whatever line it is taken from."""
        line, self.line, begins = self.line, len(self.lines), len(self.out)
        self.copy(start, end)
        self.line = line
        self.out[begins:] = self.out[begins:].replace(b"\n", b" ").replace(b"\r", b" ")

    # -- what is open ----------------------------------------------------------------------------------------------------

    def push(self, name: bytes, closes: bytes = b"") -> None:
        self.open.append(_Open(name, closes))

    def pop(self, name: bytes, at: int) -> None:
        """Closes what is open by that name, with all that is open in it; nothing where nothing is."""
        if any(o.name == name for o in self.open):
            self.go_to(at)
            while self.open:
                last = self.open.pop()
                self.say(last.closes)
                if last.name == name:
                    return

    def pop_all(self, at: int) -> None:
        self.go_to(at)
        while self.open:
            self.say(self.open.pop().closes)

    # -- reading the markup ------------------------------------------------------------------------------------------------

    def text(self, attribute: _Attribute | None) -> bytes:
        return self.source[attribute.start : attribute.end] if attribute is not None else b""

    def blank(self, at: int) -> int:
        while self.source[at : at + 1].isspace():
            at += 1
        return at

    def strip(self, start: int, end: int) -> tuple[int, int]:
        start = min(self.blank(start), end)
        while end > start and self.source[end - 1 : end].isspace():
            end -= 1
        return start, end

    def behind(self, sign: bytes, at: int) -> int:
        end = self.source.find(sign, at)
        return end + len(sign) if end >= 0 else len(self.source)

    def closing(self, at: int, end: int | None = None) -> int:
        """Where the bracket or the template text closes that opens here."""
        end = len(self.source) if end is None else end
        held, i, value, before = [_Bracket(_CLOSES[self.source[at : at + 1]], True)], at + 1, False, b"("
        while i < end:
            sign = self.source[i : i + 1]
            if held[-1].closes == b"`":  # the text of a template, up to its end or to ``${``
                if sign == b"`":
                    value, before = held.pop().is_value, sign
                    if not held:
                        return i
                elif self.source.startswith(b"${", i):
                    held.append(_Bracket(b"}", True))
                    i, value, before = i + 1, False, b"("
                i += 2 if sign == b"\\" else 1
            elif sign == held[-1].closes:
                last = held.pop()
                if not held:
                    return i
                i, value, before = i + 1, last.is_value, sign
            elif sign in _CLOSES:
                held.append(_Bracket(_CLOSES[sign], _is_value(sign, value, before)))
                i, value, before = i + 1, False, sign
            else:
                i, value, before = self.token(i, end, value, before)
        return end

    def token(self, at: int, end: int, value: bool, before: bytes) -> tuple[int, bool, bytes]:
        """One token of JavaScript that is no bracket: where it ends, whether a value ends with it, and the token. *value* and *before*: the
        same of what stands before it, since ``/`` divides a value and begins a regular expression anywhere else."""
        source, sign = self.source, self.source[at : at + 1]
        if sign.isspace():
            return at + 1, value, before
        if source.startswith((b"//", b"/*"), at):
            return min(self.behind(b"\n" if source.startswith(b"//", at) else b"*/", at + 2), end), value, before
        if sign in (b'"', b"'") or (sign == b"/" and not value):
            text = (_REGEX if sign == b"/" else _STRING).match(source, at, end)
            return (text.end() if text is not None else at + 1), True, sign
        if (word := _WORD.match(source, at, end)) is not None:
            return word.end(), word[0] not in _BEFORE_A_VALUE, word[0]
        if source.startswith((b"++", b"--"), at):
            return at + 2, value, before
        length = 2 if source.startswith(b"=>", at) else 1
        return at + length, False, source[at : at + length]

    def parts(self, start: int, end: int, by: re.Pattern[bytes] = _COMMA) -> list[tuple[int, int]]:
        """What stands between commas, or another sign, outside of all brackets and texts."""
        found, begins, i, value, before = [], start, start, False, b"("
        while i < end:
            if self.source[i : i + 1] in _CLOSES:
                i, value, before = self.closing(i, end) + 1, True, b")"
            elif (sign := by.match(self.source, i, end)) is not None:
                found.append((begins, i))
                begins = i = sign.end()
                value, before = False, b"("
            else:
                i, value, before = self.token(i, end, value, before)
        return [part for part in (self.strip(*p) for p in (*found, (begins, end))) if part[0] < part[1]]

    def attributes(self, at: int) -> tuple[list[_Attribute], int, bool]:
        """The attributes of a tag, where the tag ends, and whether it closes itself."""
        source, found = self.source, []
        while (at := self.blank(at)) < len(source):
            if source.startswith(b">", at):
                return found, at + 1, False
            if source.startswith(b"/>", at):
                return found, at + 2, True
            if source.startswith(b"{", at):  # Svelte: ``{shop}``, ``{...rest}``
                end = min(self.closing(at) + 1, len(source))
                found.append(_Attribute(b"", at, at, end))
                at = end
                continue
            key = _KEY.match(source, at)
            assert key is not None  # it matches nothing at all, too
            begins, at = at, max(key.end(), at + 1)
            sign = self.blank(at)
            if not key[0] or not source.startswith(b"=", sign):
                if key[0]:
                    found.append(_Attribute(key[0], begins, at, at))
                continue
            start, end, at = self.written(self.blank(sign + 1))
            found.append(_Attribute(key[0], begins, start, end))
        return found, len(source), False

    def written(self, at: int) -> tuple[int, int, int]:
        """Where the value of an attribute begins and ends, and where the next one can begin."""
        sign = self.source[at : at + 1]
        if sign in (b'"', b"'"):
            end = self.behind(sign, at + 1) - 1
            return at + 1, end, end + 1
        end = at
        while end < len(self.source) and not self.source[end : end + 1].isspace() and self.source[end : end + 1] != b">":
            end += 1
        return at, end, end


class _Vue(_Page):
    def read(self) -> None:
        source, at = self.source, 0
        while (found := re.compile(rb"<!--|<(?=[A-Za-z])").search(source, at)) is not None:
            if found[0] == b"<!--":
                at = self.behind(b"-->", found.end())
                continue
            tag = _TAG.match(source, found.end())
            assert tag is not None
            attributes, start, closed = self.attributes(tag.end())
            named = {a.key: a for a in attributes}
            if closed:
                if tag[0] == b"script":
                    self.script(start, start, named)
                at = start
                continue
            if tag[0] == b"template" and self.text(named.get(b"lang")) in (b"", b"html"):
                begins = len(self.out)
                at = self.markup(start)
                self.marked = (begins, len(self.out))
                continue
            end = self.source.find(b"</" + tag[0], start)
            end = end if end >= 0 else len(source)
            if tag[0] == b"script":
                self.script(start, end, named)
            at = self.behind(b">", end)

    def said(self, start: int, end: int) -> list[tuple[int, int]]:
        """``export default defineComponent({...})`` gives back what it is given, so the program has the object alone."""
        call = _DEFINES.search(self.source, start, end)
        close = self.closing(call.end() - 1, end) if call is not None else end
        if call is None or close >= end or not self.source.startswith(b"{", self.blank(call.end())):
            return [(start, end)]
        return [(start, call.start(1)), (call.end(), close), (close + 1, end)]

    def markup(self, at: int) -> int:
        """Reads a template up to its end, and gives the place behind it."""
        signs = re.compile(rb"<!--|</?(?=[A-Za-z])|\{\{")
        while (found := signs.search(self.source, at)) is not None:
            at = found.end()
            if found[0] == b"<!--":
                at = self.behind(b"-->", at)
            elif found[0] == b"{{":
                close = self.source.find(b"}}", at)
                if close < 0:
                    break
                self.value(at, close)
                at = close + 2
            else:
                tag = _TAG.match(self.source, at)
                assert tag is not None
                if found[0] == b"<":
                    at = self.element(tag)
                    continue
                at = self.behind(b">", at)
                if tag[0] == b"template" and all(o.name != b"template" for o in self.open):
                    self.pop_all(found.start())
                    return at
                self.pop(tag[0], found.start())
        self.pop_all(len(self.source))
        return len(self.source)

    def element(self, tag: re.Match[bytes]) -> int:
        attributes, behind, closed = self.attributes(tag.end())
        keys = {a.key for a in attributes}
        if b"v-pre" in keys:  # nothing in it is code
            return behind if closed or tag[0] in _VOID else self.behind(b">", self.end_of_element(tag[0], behind))
        closes = b""
        for a in attributes:
            if a.key == b"v-for":
                halves = self.parts(a.start, a.end, _IN)
                if len(halves) > 1:
                    (start, end), items = halves[0], (halves[1][0], halves[-1][1])
                    if self.source.startswith(b"(", start) and self.closing(start, end) == end - 1:
                        start, end = start + 1, end - 1
                    closes = self.loop((start, end), items) + closes
        self.component(tag)
        slot = None
        for a in attributes:
            key, _, argument = a.key.partition(b":")
            opens = a.at + a.key.find(b"[")
            if opens >= a.at and a.key.startswith((b":", b"@", b"#", b"v-")):  # ``:[name()]``, ``@[event]``, ``#[slot]``
                self.value(opens + 1, self.closing(opens, a.at + len(a.key)))
            if a.key.startswith((b"#", b"v-slot")):
                slot = a
            elif a.key.startswith((b"@", b"v-on:")):
                self.handler(a)
            elif a.key == b"v-for" or a.key in (b"v-pre", b"v-cloak", b"v-once", b"v-else"):
                continue
            elif a.start == a.end and a.key.startswith((b":", b"v-bind:")):  # ``:id`` is ``:id="id"``
                name = argument.split(b".")[0]
                if _NAME.fullmatch(_camel(name)):
                    self.go_to(a.at)
                    self.pieces.append(Piece(len(self.out) + 2, a.at + a.key.index(name), len(name)))
                    self.say(b";(" + _camel(name) + b");")
            elif a.key.startswith((b":", b".", b"v-")):
                directive = key.split(b".")[0]
                if directive.startswith(b"v-") and directive not in _DIRECTIVES:  # ``v-focus`` is ``vFocus`` in the script
                    self.go_to(a.at)
                    self.pieces.append(Piece(len(self.out) + 2, a.at, len(directive)))
                    self.say(b";(" + _camel(directive) + b");")
                self.value(a.start, a.end)
        if slot is not None and slot.start < slot.end:
            self.go_to(slot.start)
            self.say(b";")
            self.given([self.strip(slot.start, slot.end)])
            closes = b"});" + closes
        if closed or tag[0] in _VOID:
            self.say(closes)
        else:
            self.push(tag[0], closes)
        return behind

    def end_of_element(self, name: bytes, at: int) -> int:
        """Where an element closes of which nothing is read. An attribute and a comment can hold any text."""
        depth, signs = 1, re.compile(rb"<!--|</?(?=[A-Za-z])")
        while (found := signs.search(self.source, at)) is not None:
            at = found.end()
            if found[0] == b"<!--":
                at = self.behind(b"-->", at)
                continue
            tag = _TAG.match(self.source, at)
            assert tag is not None
            if found[0] == b"<":
                _, at, closed = self.attributes(tag.end())
                depth += tag[0] == name and not closed
            else:
                at = self.behind(b">", at)
                depth -= tag[0] == name
                if not depth:
                    return found.start()
        return len(self.source)

    def component(self, tag: re.Match[bytes]) -> None:
        """``<ItemRow>``, ``<item-row>`` and ``<modal>`` are ``ItemRow`` and ``Modal`` in the script; ``<form.input>`` is a member there."""
        name = tag[0]
        if b":" not in name and (name[:1].isupper() or b"-" in name or b"." in name or name.lower() not in _ELEMENTS):
            self.show(tag.start(), tag.end(), name if b"." in name else _camel(name)[:1].upper() + _camel(name)[1:])

    def handler(self, a: _Attribute) -> None:
        """``@click``: the name of a function, a function that is written there, or statements."""
        start, end = self.strip(a.start, a.end)
        if start == end:
            return
        text = self.source[start:end]
        if text.startswith((b"function", b"async function")) or text[:1] in (b"{", b"["):
            self.value(start, end)
            return
        self.go_to(start)
        self.say(b"{")
        self.copy(start, end)
        self.say(b"}")


_DEFINES = re.compile(
    rb"^[ \t]*export\s+default\s+((?:defineComponent|defineNuxtComponent|Vue\.extend)\s*)(?:<[^>()]*>\s*)?\(", re.MULTILINE
)
_DIRECTIVES = frozenset(b"v-text v-html v-show v-if v-else v-else-if v-for v-on v-bind v-model v-slot v-pre v-once v-memo v-cloak".split())


def _camel(name: bytes) -> bytes:
    first, *rest = name.split(b"-")
    return first + b"".join(part[:1].upper() + part[1:] for part in rest)


class _Svelte(_Page):
    def read(self) -> None:
        source, at = self.source, 0
        signs = re.compile(rb"<!--|</?(?=[A-Za-z])|\{")
        while (found := signs.search(source, at)) is not None:
            at = found.end()
            if found[0] == b"<!--":
                at = self.behind(b"-->", at)
            elif found[0] == b"{":
                close = self.closing(found.start())
                self.braces(found.start(), close)
                at = close + 1
            else:
                tag = _TAG.match(source, at)
                assert tag is not None
                if found[0] == b"</":
                    self.pop(tag[0], found.start())
                    at = self.behind(b">", at)
                else:
                    at = self.element(tag)
        self.pop_all(len(source))

    def element(self, tag: re.Match[bytes]) -> int:
        attributes, behind, closed = self.attributes(tag.end())
        if tag[0] in (b"script", b"style"):
            end = behind if closed else self.source.find(b"</" + tag[0], behind)
            end = end if end >= 0 else len(self.source)
            if tag[0] == b"script" and not any(o.name for o in self.open):
                self.script(behind, end, {a.key: a for a in attributes})
            return end if closed else self.behind(b">", end)
        if b":" not in tag[0] and (tag[0][:1].isupper() or b"." in tag[0]):
            self.show(tag.start(), tag.end(), tag[0])
        lets: list[tuple[int, int]] = []
        for a in attributes:
            kind, _, what = a.key.partition(b":")
            if kind == b"let":  # ``let:item`` and ``let:item={row}`` give a name to what stands in the element
                name = a.at + len(b"let:")
                lets.append((a.start + 1, a.end - 1) if a.start < a.end else (name, name + len(what)))
            elif kind in (b"use", b"transition", b"in", b"out", b"animate") and what:
                self.action(a, what)
            elif a.start == a.end:
                if kind in (b"bind", b"class", b"style") and _NAME.fullmatch(what):  # ``bind:value`` is ``bind:value={value}``
                    self.value(a.at + len(kind) + 1, a.at + len(a.key))
            else:
                self.inside(a.start, a.end)
        closes = b""
        if lets:
            self.go_to(lets[0][0])
            self.say(b";(({ ")
            for start, end in lets:
                self.copy(start, end)
                self.say(b", ")
            self.say(b"}) => {")
            closes = b"});"
        if closed or tag[0] in _VOID:
            self.say(closes)
        else:
            self.push(tag[0], closes)
        return behind

    def action(self, a: _Attribute, what: bytes) -> None:
        """``use:tooltip={{ text }}`` calls ``tooltip`` with the element and this."""
        name = what.split(b"|")[0]
        if _NAME.fullmatch(name):
            start = a.at + a.key.index(b":") + 1
            self.go_to(start)
            self.say(b";")
            self.copy(start, start + len(name))
            self.say(b"(null")
            if a.start < a.end:
                self.say(b", (")
                self.copy(a.start + 1, a.end - 1)
                self.say(b")")
            self.say(b");")

    def inside(self, start: int, end: int) -> None:
        """The braces in a value: ``{save}``, ``"{format(5)} of {n}"``."""
        while 0 <= (at := self.source.find(b"{", start, end)):
            start = self.closing(at, end) + 1
            self.braces(at, start - 1)

    def written(self, at: int) -> tuple[int, int, int]:
        sign = self.source[at : at + 1]
        if sign == b"{":
            end = min(self.closing(at) + 1, len(self.source))
            return at, end, end
        if sign not in (b'"', b"'"):
            return super().written(at)
        end = at + 1
        while end < len(self.source) and self.source[end : end + 1] != sign:
            end = self.closing(end) + 1 if self.source.startswith(b"{", end) else end + 1
        return at + 1, end, end + 1

    def braces(self, at: int, close: int) -> None:
        """``{expression}``, ``{...rest}``, or a block of Svelte: ``{#each load() as item, i (item.id)}``."""
        found = _BLOCK.match(self.source, at, close)
        assert found is not None  # it begins with a brace
        sign, word, start = found[1], found[2], found.end()
        if sign == b"/":
            self.pop(b"{#" + word, at)
        elif sign == b"#":
            self.begin(word, start, close)
        elif sign == b":":
            self.go_on(word, start, close, at)
        elif sign == b"@" and word == b"const":
            self.go_to(start)
            self.say(b"const ")
            self.copy(start, close)
            self.say(b";")
        elif not (sign == b"@" and word == b"debug"):
            self.value(start, close)

    def begin(self, word: bytes, start: int, close: int) -> None:
        name = b"{#" + word
        self.go_to(start)
        if word == b"if":
            self.condition(b"if", start, close)
            self.push(name, b"}")
        elif word == b"each":
            halves = self.parts(start, close, _AS)
            if len(halves) > 1:
                names, items = halves[-1], (start, halves[-2][1])
            else:  # ``{#each { length: 8 }, n}``
                items, names = (*self.parts(start, close), (close, close), (close, close))[:2]
            key = None
            if self.source[names[1] - 1 : names[1]] == b")" and names[0] < names[1]:  # ``item (item.id)``
                begins = names[0]
                while begins < names[1] and not (self.source.startswith(b"(", begins) and self.closing(begins, names[1]) == names[1] - 1):
                    begins = self.closing(begins, names[1]) + 1 if self.source[begins : begins + 1] in _CLOSES else begins + 1
                key, names = (begins + 1, names[1] - 1), self.strip(names[0], begins)
            closes = self.loop(names, items)
            if key is not None:
                self.value(*key)
            self.push(name, closes)
        elif word == b"await":
            then, caught = (self.parts(start, close, word) for word in (_THEN, _CATCH))
            what = then[0] if len(then) > 1 else caught[0] if len(caught) > 1 else (start, close)
            self.say(b"{const $waited = (")
            self.copy(*what)
            self.say(b");{")
            self.push(name, b"}}")
            if len(then) > 1:
                self.waited(b"then", then[1])
            elif len(caught) > 1:
                self.waited(b"catch", caught[1])
        elif word == b"snippet":
            self.say(b"function ")
            self.copy(start, close)
            self.say(b"{")
            self.push(name, b"}")
        else:  # ``{#key item.id}``
            self.value(start, close)
            self.say(b"{")
            self.push(name, b"}")

    def go_on(self, word: bytes, start: int, close: int, at: int) -> None:
        """``{:else if ...}``, ``{:else}``, ``{:then value}``, ``{:catch error}``: another part of the block that is open."""
        while self.open and not self.open[-1].name.startswith(b"{#"):
            self.go_to(at)
            self.say(self.open.pop().closes)
        if not self.open:
            return
        self.go_to(at)
        if word == b"else if":
            self.condition(b"} else if", start, close)
        elif word == b"else" and self.open[-1].name == b"{#if":
            self.say(b"} else {")
        elif word == b"else":  # of a loop without items: the names of the loop mean nothing there
            self.say(self.open[-1].closes + b"{")
            self.open[-1].closes = b"}"
        else:
            self.waited(word, self.strip(start, close))

    def condition(self, word: bytes, start: int, close: int) -> None:
        self.say(word + b" (")
        self.copy(start, close)
        self.say(b") {")

    def waited(self, word: bytes, name: tuple[int, int]) -> None:
        self.go_to(name[0])
        self.say(b"}{")
        if name[0] < name[1]:
            self.say(b"const ")
            self.copy(*name)
            self.say(b" = await $waited;" if word == b"then" else b" = null as any;" if self.language != "js" else b" = null;")
