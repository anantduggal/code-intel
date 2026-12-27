"""The lines that ask for a function without a name. No line can name the one in ``app.get("/orders/:id", (req) => ...)``: a route is asked for by
its path, an event, ``socket.on("done", () => ...)``, by its text, in a request that is put together, on a page, in the settings of a proxy. Who asks
can also be outside of the project, so these lines are told and never called all."""

from __future__ import annotations

import functools
import json
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from collections.abc import Set as AbstractSet
from itertools import groupby
from operator import attrgetter
from pathlib import Path
from typing import Any, Literal, NamedTuple, TypedDict

from code_intel.constants import PATH_TEXTS, UNREAD_REQUESTS
from code_intel.db import LINKS, GraphStore
from code_intel.graph import CONFIDENT
from code_intel.mcp.code import Source
from code_intel.mcp.room import Place
from code_intel.skills.grammar import can_be_given
from code_intel.skills.sites import Mounts, _is_code
from code_intel.skills.source import MAX_FILE_BYTES, Match, is_a_comment_line, pieces
from pipeline.doc_paths import is_docs
from pipeline.frameworks.route_match import path_parts
from pipeline.languages.of_file import as_file_says, suffix
from pipeline.source import read_source

_NEAR = 300  # characters of a line on both sides of a word: a line can be as long as a file
_BEGINS = re.compile(
    r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|(?<=[^\W\d_])(?=\d)"
)  # a word in ``updateValue``, ``HTMLPage``, ``player1``
_COMPUTED = re.compile(r"\$\{[^}]*\}")
#: What is computed in a text of any language: ``{kind}``, ``$kind``, ``%s``.
_HOLE = re.compile(r"\$?\{[^{}]*\}|\$\w+|%[-+ #0-9.]*[a-zA-Z]")
#: What is not the route's own text in a segment: ``:id``, ``:id(\\d+)``, ``{id}``, ``[id]``, ``*``.
_PARAMETER = re.compile(r":\w+(?:\([^)]*\))?|\{[^}]*\}|\[[^\]]*\]|\([^)]*\)|[*?+]")
_IN_ONE = r"""[^/?#&\s"'<>|\\`]+"""  # a segment of a path, as it stands in a text or on a page
#: One behind a "/", one before it, and one that a text begins with: that of ``GET /orders HTTP/1.1``, but none of ``all orders``.
_SEGMENT = re.compile(rf"(?<=/){_IN_ONE}|(?:^|(?<=[\s=(\"'])){_IN_ONE}(?=/)|^{_IN_ONE}(?=[?#&]|$)")
_ALONE = re.compile(r"""[^\s"'`,;:=|(){}<>\[\]]+(?::[^\s"'`,;:=|(){}<>\[\]]+)*""")  # what stands without a space, ``order:done``
_ROOT = re.compile(r"(?:(?:https?:)?//[^/?#\s]+)?/(?:[?#]\S*)?")  # what asks for ``/``: that alone, or behind a host
_MEMBER = re.compile(r"[\w$]+")
_PAGES = frozenset({".html", ".htm"})
#: Clients that are made from the type of a server, where a path is a row of members, ``client.orders[":id"].$get()``:
#: https://hono.dev/docs/guides/rpc, https://elysiajs.com/eden/treaty/overview
_BY_MEMBERS = ("hono/client", "@elysiajs/eden")


class Asked(TypedDict):
    looked_for: str  # ``/orders`` for ``/api/orders/:id``, ``order:…`` where the rest is computed; "" where nothing of it is written
    any: Literal["", "address", "text"]  # nothing is written, ``*``, ``/:id``, ``${kind}``: any one can be meant, and no search says which
    lines: (
        list[Place] | None
    )  # None: too many files have it to look at them. Where any address can be meant, the requests that nobody can read


class _Text(NamedTuple):
    """What a function is asked for by. Of a path that is its last part with a word: who asks may have the beginning from elsewhere."""

    fixed: tuple[str, ...]  # what is written of it, between that what is computed
    is_path: bool

    @property
    def word(self) -> str:
        """The longest one: a line is looked at that has it. Of a text of signs alone, ``/`` or ``->``, that is the text; "" where nothing of it
        is written, and any can be meant."""
        return _longest(self.fixed)

    def __str__(self) -> str:
        text = " ".join("…".join(self.fixed).split())
        return f"/{text}" if self.is_path and text != "/" else text

    def may_fit(self, m: Match) -> bool:
        """Whether the letters beside a word leave it open that a text around it fits, as those of ``send`` do not for ``end``: most places go."""
        if not _small(self.word):
            return True
        most = max(map(len, self.fixed))
        first, last = m.col, m.col + len(m.name)
        while first and m.col - first <= most and m.text[first - 1].isalnum():
            first -= 1
        while last < len(m.text) and last - m.col <= most and m.text[last].isalnum():
            last += 1
        if "%" in m.text[max(0, first - 8) : first]:  # ``%sorders``: the "s" is none of its letters
            return True
        there = m.text[first:last]
        return any(there.lower() in _small(fixed) for fixed in self.fixed) or (len(self.fixed) > 1 and m.name in _words(there))

    def fits(self, text: str, *, is_cut: bool) -> bool:
        """Whether a text is this one, or a piece of it that something computed stands beside, ``order:${kind}``."""
        if self.is_path and self.word == "/":
            return _ROOT.fullmatch(text) is not None
        return any(self._fits(part, is_cut) for part in (_SEGMENT.findall(text) if self.is_path else [text]))

    def _fits(self, text: str, is_cut: bool) -> bool:
        if not _small(self.word):
            return text == self.word
        parts = _HOLE.split(text)
        there = [part for part in parts if _small(part)]
        for fixed in filter(_small, self.fixed):
            whole = _small(fixed)
            if text == fixed or (len(parts) == 1 and _small(text) == whole):
                return True
            if len(self.fixed) > 1 and any(_has(_words(part), _words(fixed)) for part in there):
                return True
            if there and (is_cut or len(parts) > 1) and all(_small(part) in whole for part in there):
                return True
        return False


def asking_lines(unnamed: Mapping[str, Any], source: Source, store: GraphStore, most: int) -> dict[str, Asked]:
    """Of the functions ``unnamed`` (id -> node) by their names, looked for in ``most`` files for each."""
    if not unnamed:
        return {}
    handed, paths = _handed(store), _routes(store)
    texts = {i: [*dict.fromkeys(map(_of_a_path, paths.get(i, ())))] or _of_a_call(handed.get(i, ())) for i in unnamed}
    lines, too_many = _lines_with({text for each in texts.values() for text in each if text.word}, source, store, most)
    requests = _requests(store)
    calls = {id(each): each for each in handed.values()}  # the functions of an object share theirs
    told = _Told([said for each in calls.values() for said in each], _noted(store, PATH_TEXTS), requests)
    unread = {(path, line) for path, line in _noted(store, UNREAD_REQUESTS)}
    found: dict[str, set[Place] | None] = {str(node[1]): set() for node in unnamed.values()}
    looked_for: dict[str, dict[str, None]] = defaultdict(dict)
    any_one: dict[str, Literal["address", "text"]] = {}
    for i, each in texts.items():
        name = str(unnamed[i][1])
        for text in each:
            asking = {
                line.place
                for line in lines[text]
                if line.times > told.times(text, line, i, handed.get(i, ())) and not _is_in(line, unnamed[i])
            }
            if text.word:
                looked_for[name][str(text)] = None
            else:
                asking |= unread if text.is_path else set()
                any_one[name] = "address" if text.is_path else "text"
            there = found[name]
            found[name] = None if there is None or text in too_many else there | asking
    return {
        name: {
            "looked_for": " or ".join(looked_for[name]),
            "any": any_one.get(name, ""),
            "lines": sorted(places) if places is not None else None,
        }
        for name, places in found.items()
    }


class _Line(NamedTuple):
    place: Place
    text: str
    times: int  # that a text with the word fits


def _is_in(line: _Line, node: Any) -> bool:
    """Whether the line stands in the function itself."""
    return line.place[0] == node[3] and node[4] is not None and node[5] is not None and node[4] < line.place[1] < node[5]


def _lines_with(texts: AbstractSet[_Text], source: Source, store: GraphStore, most: int) -> tuple[dict[_Text, list[_Line]], set[_Text]]:
    """The lines with each text, and the texts that more files than ``most`` have."""
    found, too_many, by_word = defaultdict[_Text, list[_Line]](list), set[_Text](), defaultdict[str, list[_Text]](list)
    for text in texts:
        by_word[text.word].append(text)
    by_members = _has_a_client_by_members(store) if texts else False
    for root, mounts in Mounts.by_root(source.roots) if texts else ():
        fitting: dict[_Text, list[Match]] = defaultdict(list)
        for path, there in groupby(pieces(root, sorted(by_word)), key=attrgetter("path")):
            is_code, is_page = _is_code(as_file_says(root, path)), suffix(path) in _PAGES
            for m in () if is_docs(path) else there:
                if texts_there := [text for text in by_word[m.name] if text.may_fit(m)]:
                    around = _around(m, is_code=is_code, is_page=is_page, by_members=by_members)
                    for text in texts_there:
                        if any(text.fits(each, is_cut=is_cut) for each, is_cut in around):
                            fitting[text].append(m)
        too_many |= {text for text, there in fitting.items() if len({m.path for m in there}) > most}
        by_file: dict[str, dict[Match, list[_Text]]] = defaultdict(lambda: defaultdict(list))
        for text, m in ((text, m) for text, there in fitting.items() if text not in too_many for m in there):
            by_file[m.path][m].append(text)
        times: dict[tuple[_Text, str, int, str], int] = defaultdict(int)
        for path, there in by_file.items():
            for m in _that_can_ask(root, path, there, by_members=by_members):
                for text in there[m]:
                    times[text, path, m.line, m.text] += 1
        for (text, path, number, line), n in times.items():
            found[text].append(_Line((mounts.to_graph(path), number), line, n))
    return found, too_many


def _around(m: Match, *, is_code: bool, is_page: bool, by_members: bool) -> list[tuple[str, bool]]:
    """The text around a word up to the next quotes or code on the line, and whether it is cut there; in a file that is no code also what
    stands there without a space, ``- event: done``."""
    first = max(0, m.col - _NEAR)
    line, begin = m.text[first : m.col + len(m.name) + _NEAR], m.col - first
    end = begin + len(m.name)
    left, right = max(line.rfind(sign, 0, begin) for sign in "\"'`}") + 1, len(line)
    for sign in ('"', "'", "`", "${"):
        right = at if -1 < (at := line.find(sign, end, right)) else right
    is_whole = 0 < left and right < len(line) and line[left - 1] == line[right]
    is_added = line[: max(left - 1, 0)].rstrip()[-1:] == "+" or line[right + 1 :].lstrip()[:1] == "+"
    texts = [(line[left:right], not is_whole or is_added)]
    for pattern in (*(() if is_code else (_ALONE,)), *((_MEMBER,) if by_members else ())):
        for part in pattern.finditer(line):
            is_shown = is_page and "/" not in part[0] and line[: part.start()][-1:] != "="  # ``<a data-kind=done>done</a>``
            if part.start() <= begin and end <= part.end() and not is_shown:
                texts.append((part[0], False))
    return texts


def _that_can_ask(root: Path, path: str, matches: Collection[Match], *, by_members: bool) -> Iterable[Match]:
    """In code by its grammar; in a page, in settings or a script each, but on a line that is a comment."""
    written = as_file_says(root, path)
    if not _is_code(written):
        yield from (m for m in matches if not is_a_comment_line(m.text) or "-->" in m.text[: m.col])
        return
    try:
        source = read_source(root / path, fresh=True) if (root / path).stat().st_size <= MAX_FILE_BYTES else b""
    except OSError:
        return
    begins = [0, *(at.end() for at in re.finditer(b"\n", source))]
    for m in matches:
        at = begins[m.line - 1] + len(m.text[: m.col].encode()) if source and m.line <= len(begins) else 0
        if not source or can_be_given(source, suffix(written), at, at + len(m.name.encode()), by_members=by_members):
            yield m


class _Said(NamedTuple):
    """What a call says that hands a function on."""

    text: str  # as it is written: ``"done"``
    place: Place  # of that text
    method: str  # ``on``


def _handed(store: GraphStore) -> dict[str, list[_Said]]:
    """Of each function that is written in a call, what this call says and those around it: ``app.get("/orders", wrap("one", () => ...))``.
    The functions of one object say the same, which is noted on the first of them."""
    rows = store.query("SELECT id, file_path, metadata FROM CodeNode WHERE kind = 'Function' AND instr(metadata, '\"said') > 0")
    noted = {i: (path, json.loads(metadata)) for i, path, metadata in rows}
    said = {i: [_Said(text, (path, line), method) for text, line, method in each.get("said", ())] for i, (path, each) in noted.items()}
    return {i: said.get(each.get("said_with", i), []) for i, (_, each) in noted.items()}


def _routes(store: GraphStore) -> dict[str, list[str]]:
    """The paths that lead to a function, with what they are mounted under."""
    paths = defaultdict[str, list[str]](list)
    for i, metadata in store.query(f"SELECT b.id, a.metadata FROM {LINKS} WHERE r.type = 'ROUTES_TO' AND instr(b.metadata, '\"said') > 0"):
        if path := json.loads(metadata or "{}").get("route_path"):
            paths[i].append(path)
    return paths


def _of_a_call(said: Collection[_Said]) -> list[_Text]:
    """In the order of the code. Where one of its texts is a path, that: ``router.get("order", "/orders/:id", ...)`` has a name, too."""
    inside = [(call.text[1:-1], call.text.startswith("`")) for call in said]
    paths = dict.fromkeys(_of_a_path(_COMPUTED.sub("*", text)) for text, _ in inside if text.startswith("/"))
    texts = dict.fromkeys(_Text(tuple(_COMPUTED.split(text)) if is_template else (text,), False) for text, is_template in inside)
    return [*paths] or [text for text in texts if text.word] or [*texts]


def _of_a_path(path: str) -> _Text:
    parts = [_Text(tuple(_PARAMETER.split(part)), True) for part in reversed(path_parts(path))]
    return next((text for text in parts if text.word), _Text(("", ""), True)) if parts else _Text(("/",), True)


def _apart(text: str) -> tuple[str, ...]:
    return tuple(word.lower() for word in re.findall(r"[^\W_]+", text))


@functools.lru_cache(maxsize=4096)
def _longest(fixed: tuple[str, ...]) -> str:
    """`_Text.word`, which each place with the word is asked for: hundreds of thousands, of a few hundred texts."""
    return max((word for part in fixed for word in _words(part)), key=len, default=fixed[0] if len(fixed) == 1 else "")


def _words(text: str) -> tuple[str, ...]:
    return _apart(_BEGINS.sub(" ", text))


@functools.lru_cache(maxsize=4096)
def _small(text: str) -> str:
    """Without signs and capitals: Vue takes ``update-value`` for ``updateValue``, Express ``/Orders`` for ``/orders``."""
    return "".join(_apart(text))


def _has(words: tuple[str, ...], part: tuple[str, ...]) -> bool:
    """Whether the words of the part stand there one behind the other."""
    return any(words[n : n + len(part)] == part for n in range(len(words) - len(part) + 1))


class _Request(NamedTuple):
    place: Place
    path: str
    leads: bool  # to a route of the project, surely
    runs: frozenset[str]  # the functions that it may lead to


def _requests(store: GraphStore) -> list[_Request]:
    runs, routed, sure = defaultdict[str, set[str]](set), defaultdict[str, set[str]](set), set[str]()
    for route, function in store.query(f"SELECT a.id, b.id FROM {LINKS} WHERE r.type = 'ROUTES_TO'"):
        routed[route].add(function)
    for request, route, confidence in store.query(f"SELECT a.id, b.id, r.confidence FROM {LINKS} WHERE r.type = 'CALLS_ENDPOINT'"):
        runs[request] |= routed[route]
        sure |= {request} if confidence >= CONFIDENT else set()
    rows = store.query("SELECT id, file_path, start_line, metadata FROM CodeNode WHERE kind = 'APICall'")
    said = [(i, (path, line), json.loads(metadata or "{}").get("url_path", "")) for i, path, line, metadata in rows]
    return [_Request(place, path, i in sure, frozenset(runs[i])) for i, place, path in said]


class _Told:
    """How often a line has a text that fits and asks for nothing new: in the path of a route or of a mount, in a request that a link leads to its
    route, and in another ``on("done", ...)``, which waits for the event, too."""

    def __init__(self, calls: Iterable[_Said], paths: Iterable[tuple[str, tuple[int, str]]], requests: Iterable[_Request]) -> None:
        self._calls, self._paths = defaultdict[Place, set[_Said]](set), defaultdict[Place, set[str]](set)
        self._requests = defaultdict[Place, list[_Request]](list)
        for call in calls:
            self._calls[call.place].add(call)
        for path, (line, text) in paths:
            self._paths[path, line].add(text)
        for request in requests:
            self._requests[request.place].append(request)

    def times(self, text: _Text, line: _Line, function: str, own: Collection[_Said]) -> int:
        methods = set[str]() if text.is_path else {said.method for said in own}
        calls = {call.text for call in self._calls[line.place] if call in own or call.method in methods}
        told = sum(text.fits(one[1:-1], is_cut=False) for one in self._paths[line.place] | calls)
        if methods:  # ``on("done", ended)`` gets a function that has a name
            named = "|".join(map(re.escape, sorted(methods)))
            waits = re.finditer(rf"""\b(?:{named})\s*\(\s*(["'`])((?:(?!\1).)*)\1\s*,""", line.text)
            told = max(told, sum(text.fits(m[2], is_cut=False) for m in waits))
        return told + sum(text.fits(r.path, is_cut=False) for r in self._requests[line.place] if r.leads or function in r.runs)


def _noted(store: GraphStore, note: str) -> list[tuple[str, Any]]:
    """What the files say of themselves under this key, one by one."""
    rows = store.query(f"SELECT file_path, metadata FROM CodeNode WHERE kind = 'File' AND instr(metadata, '\"{note}\"') > 0")
    return [(path, each) for path, metadata in rows for each in json.loads(metadata).get(note, ())]


def _has_a_client_by_members(store: GraphStore) -> bool:
    imports = " OR ".join(f"instr(metadata, '\"{package}\"') > 0" for package in _BY_MEMBERS)
    return bool(store.query(f"SELECT 1 FROM CodeNode WHERE kind = 'File' AND ({imports}) LIMIT 1"))
