"""The requests that a project sends through functions of its own: ``get("/orders")``, where ``get`` hands it on until some ``fetch(url)``
sends it.

Each file has noted what it says itself (:mod:`pipeline.languages.ts_sends`). Here every request that has a parameter in its address is
followed to who calls the function around it, and from there on, until the address leads to a route or nothing of it is left open. The request
is that of this call: the ``fetch`` in the middle says nothing of where it goes, and the page says all of it.
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Callable, Iterable, Iterator, Mapping, Set
from functools import partial
from itertools import islice, product
from typing import NamedTuple, NotRequired, TypeAlias, TypedDict

from code_intel.constants import SENDS, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from pipeline.frameworks.route_match import ANY

#: A text: what is written, with ANY for what is computed, or a list that begins with what it is: ``joined`` with the parts, ``hole`` with
#: the place of a parameter, and its defaults: where an object is given without that key, and where nothing is given, an empty list for none;
#: ``result`` with a function and what it gets, ``either`` with several, ``resolved`` with a path and its base, ``field`` with the class whose
#: code reads ``this.base`` and that name, ``changed`` with one that something unknown was done to, ``.replace()``. ``nothing`` and ``null`` are
#: ``undefined`` and ``null``, and ``else`` and ``or`` are ``a ?? b`` and ``a || b``.
Said: TypeAlias = "str | list[Said]"
#: What a call gives, in the order of the code: the place, ``0`` or ``1.method``, and the text. ``1.*`` is what the object there spreads. The place
#: ``this`` has the class of the object that a method is called on: ``made`` for one of that very class, ``typed`` for one that can be of a class
#: which extends it, and ``same`` for the object that the code around is called on.
Given: TypeAlias = "list[list[Said]]"


class SentRequest(TypedDict):
    of: str  # the function whose parameters are the holes, as ``path:name:Kind``
    line: int
    column: int
    method: Said
    address: Said
    settable: list[str]
    unsure: list[str]


class SentCall(TypedDict):
    function: str  # that is called
    of: str  # the function around the call whose parameters it hands on; "" where there are none
    line: int
    column: int
    owner: str  # the symbol around the call
    given: Given


class SendNotes(TypedDict):
    file: str  # its path without the folder that a mount puts before it
    requests: list[SentRequest]
    calls: list[SentCall]
    texts: dict[str, list[Said]]  # function -> each text that it gives back
    fields: dict[str, dict[str, Said]]  # class -> field -> what it gives that itself, an empty list for nothing
    read: NotRequired[
        dict[str, dict[str, list[str]]]
    ]  # each of these -> ``api.ts:API`` that it is read from -> the files that write into it


_OPEN = "\2"  # a parameter of the function around, whose callers say what it is
_CHANGED = "\3"  # something unknown was done to what follows
_APART = "\4"  # what follows is said of the objects of one class, and others give another text
_NOTHING, _NULL = "\5", "\6"  # ``undefined``, ``null``
_NOT_GIVEN = "\7"  # a parameter that a call leaves out, and that has no default
_NO_TEXT = frozenset({_NOTHING, _NULL, _NOT_GIVEN})
_MOST_CALLS = 6  # from one to the next, between the page and the one that sends
_MOST_READ = 2_000  # parts of texts for one call
_MOST_WAYS = 16  # texts that one can be


class Way(NamedTuple):
    """A method and an address that a call may send. With ANY for each part that is not known."""

    method: str  # "" where none is given
    address: str
    changed: bool  # something unknown was done to a part of it
    is_open: bool  # who calls the function around says more of the address
    any_method: bool  # and of the method
    apart: bool = False  # it is one for itself, however little it says beside another


class Leads(NamedTuple):
    """Where one goes."""

    routes: frozenset[str]
    surely: bool  # to one of them: each part that is not known stands where it has a parameter


class OwnRequest(NamedTuple):
    """The request of one call."""

    file: str
    call: SentCall
    sent: SentRequest
    way: Way
    unsure: bool  # it is one of several, or changed
    changed: bool  # something unknown is done to it: it says less than one of several that are read


class _Env(NamedTuple):
    """What stands in the holes of a text: what a call gave, and what stands in the holes of that."""

    given: Given
    outer: _Env | None  # None: the holes there are open
    inside: frozenset[str] = frozenset()  # the functions whose results are being read: one can lead in a circle


class OwnRequests(NamedTuple):
    found: list[OwnRequest]
    passed_on: set[tuple[str, int, int]]  # file, line and column of each request that goes where its callers say, ``fetch(url)``


def replaced_by(graph: KnowledgeGraph) -> dict[str, list[str]]:
    """Method -> those of its base classes and interfaces that it takes the place of; the ids without the folder that a frontend is put in."""
    found: dict[str, list[str]] = defaultdict(list)
    for e in graph.get_edges(EdgeType.IMPLEMENTS):
        if e.source_id.endswith(f":{NodeKind.METHOD}") and e.target_id.endswith(f":{NodeKind.METHOD}"):
            found[e.source_id.removeprefix("frontend/")].append(e.target_id.removeprefix("frontend/"))
    return found


class Extending(NamedTuple):
    """The classes of a project, each with others; the ids without the folder that a frontend is put in."""

    above: Mapping[str, list[str]]  # those that it extends
    below: Mapping[str, list[str]]  # those that extend it


def extending(graph: KnowledgeGraph) -> Extending:
    above, below = defaultdict[str, list[str]](list), defaultdict[str, list[str]](list)
    for e in graph.get_edges(EdgeType.EXTENDS):
        one, other = e.source_id.removeprefix("frontend/"), e.target_id.removeprefix("frontend/")
        above[one].append(other)
        below[other].append(one)
    return Extending(above, below)


def reached(name: str, links: Mapping[str, list[str]]) -> list[str]:
    """All that a class leads to, the nearest first."""
    found = {name: None}
    todo = deque(found)
    while todo:
        new = dict.fromkeys(other for other in sorted(links.get(todo.popleft(), ())) if other not in found)
        found |= new
        todo += new
    return [*found][1:]


def _set_outside(graph: KnowledgeGraph, extends: Extending, fields: Iterable[tuple[str, str]]) -> set[tuple[str, str]]:
    """Those of the *fields*, each a class and a name, that other code than its own classes gives a value: ``api.base = "/v2"``."""
    asked = {f"{of.rpartition(':')[0]}.{name}:{NodeKind.FIELD}": (of, name) for of, name in fields}
    found = set[tuple[str, str]]()
    for e in graph.get_edges(EdgeType.WRITES) if asked else ():
        field = asked.get(e.target_id.removeprefix("frontend/"))
        if field is not None and field not in found:
            writer = e.source_id.removeprefix("frontend/").rpartition(":")[0]  # a method, or the class around it
            by = {f"{writer}:{NodeKind.CLASS}", f"{writer.rpartition('.')[0]}:{NodeKind.CLASS}"}
            if by.isdisjoint((field[0], *reached(field[0], extends.above), *reached(field[0], extends.below))):
                found.add(field)
    return found


def own_requests(graph: KnowledgeGraph, leads: Callable[[Way], Leads]) -> OwnRequests:
    """The requests that calls of the project's own functions send. ``leads``: the routes that one can lead to."""
    notes: dict[str, SendNotes] = {
        n.file_path: held for n in graph.iter_nodes() if n.kind == NodeKind.FILE and (held := (n.metadata or {}).get(SENDS))
    }
    found = OwnRequests([], set())
    if notes:
        bases = replaced_by(graph)
        extends = extending(graph)
        for mount in sorted({path.removesuffix(held["file"]) for path, held in notes.items()}):  # the notes say no mount
            of_it = {path: held for path, held in notes.items() if path == mount + held["file"]}
            fields = (
                (mount.removeprefix("frontend/") + of, name)
                for held in of_it.values()
                for of, names in held["fields"].items()
                for name in names
            )
            outside = _set_outside(graph, extends, fields)
            project = _Project(of_it, mount, bases, extends, outside, leads)
            found.found.extend(project.requests())
            found.passed_on.update(project.passed_on)
    return found


class _Caller(NamedTuple):
    file: str
    call: SentCall
    is_sure: bool  # it runs this function, and none that takes its place


class _Project:
    def __init__(
        self,
        notes: Mapping[str, SendNotes],
        mount: str,
        bases: Mapping[str, list[str]],
        extends: Extending,
        set_outside: Set[tuple[str, str]],
        leads: Callable[[Way], Leads],
    ) -> None:
        self._notes, self._mount, self._bases, self._extends, self._leads = notes, mount.removeprefix("frontend/"), bases, extends, leads
        self.passed_on: set[tuple[str, int, int]] = set()
        self._replaced = {base for those in bases.values() for base in those}
        self._left = 0  # of `_MOST_READ`
        self._texts: dict[str, list[Said]] = {name: said for held in notes.values() for name, said in held["texts"].items()}
        self._fields: dict[str, dict[str, Said]] = {name: given for held in notes.values() for name, given in held["fields"].items()}
        self._set_outside = set_outside
        self._lines: tuple[dict[str, list[str]], dict[str, list[str]]] = ({}, {})  # see _above and _below
        self._calls: dict[str, list[tuple[str, SentCall]]] = defaultdict(list)
        for path, held in sorted(notes.items()):
            for call in held["calls"]:
                self._calls[call["function"]].append((path, call))

    def requests(self) -> Iterator[OwnRequest]:
        for path, held in sorted(self._notes.items()):
            for sent in held["requests"]:
                yield from self._follow(path, sent, sent["of"], [], is_sure=True)

    def _callers(self, function: str) -> list[_Caller]:
        """The calls of a function, and those of what it takes the place of in a base class or an interface."""
        found = [_Caller(path, call, self._mount + function not in self._replaced) for path, call in self._calls.get(function, ())]
        been, todo = {function}, [function]
        while todo:
            for base in self._bases.get(self._mount + todo.pop(), ()):
                if (name := base.removeprefix(self._mount)) not in been:
                    been.add(name)
                    todo.append(name)
                    found += [_Caller(path, call, is_sure=False) for path, call in self._calls.get(name, ())]
        return found

    def _follow(self, file: str, sent: SentRequest, function: str, chain: list[_Caller], *, is_sure: bool) -> Iterator[OwnRequest]:
        env: _Env | None = None
        for caller in reversed(chain):
            env = _Env(caller.call["given"], env)
        self._left = _MOST_READ
        methods, addresses = self._read(sent["method"], env), self._read(sent["address"], env)
        # ``jwk({ keys })`` for ``jwk({ jwks_uri })``: a call that gives no address sends no request
        asked = [address for address in addresses if address and address not in _NO_TEXT]
        verbs = dict.fromkeys("" if method in _NO_TEXT else method for method in methods)
        every = [_way(method, address) for method, address in islice(product(verbs, asked), _MOST_WAYS * 2)]
        ways, different = _fullest(every), {(way.method, _path_of(way.address)) for way in every}
        leads = {way: self._leads(way) for way in ways}
        is_open = any(way.any_method or (way.is_open and not leads[way].surely) for way in ways)
        callers = self._callers(function) if is_open else []
        if callers and len(chain) < _MOST_CALLS:
            if not chain:
                self.passed_on.add((file, sent["line"], sent["column"]))
            been = {function, sent["of"], *(caller.call["of"] for caller in chain)}  # ``get = (url) => fetch(url).catch(() => get(url))``
            again = [caller for caller in callers if caller.call["of"] in been]
            is_sure &= not any(self._changes(sent, chain, caller, addresses) for caller in again)
            for caller in callers:
                if caller.call["of"] not in been:
                    yield from self._follow(file, sent, caller.call["of"], [*chain, caller], is_sure=is_sure and caller.is_sure)
        elif chain:  # else it is the request in the middle, which says itself where it goes
            last = chain[-1]
            # ``id ? `/teams/${id}/items` : "/items"``: each leads to its own. One that can lead to several, ``/x/${args[0]}``, stays beside them where
            # one of its routes is not among those.
            chosen, led = list[Way](), set[str]()
            for way in sorted(ways, key=lambda way: len(leads[way].routes)):
                if not leads[way].routes <= led:
                    chosen.append(way)
                    led |= leads[way].routes
            for way in chosen or ways[:1]:
                changed = not is_sure or way.changed
                yield OwnRequest(last.file, last.call, sent, way, changed or len(different) > 1, changed)

    def _changes(self, sent: SentRequest, chain: list[_Caller], caller: _Caller, addresses: list[str]) -> bool:
        """Whether a function that calls itself does so with another address: ``get = (url, n) => n ? get(`${url}/1`, 0) : fetch(url)``."""
        env: _Env | None = None
        for each in reversed([*chain, caller]):
            env = _Env(each.call["given"], env)
        return self._read(sent["address"], env) != addresses

    # -- texts ---------------------------------------------------------------------------------------------------------

    def _read(self, said: Said, env: _Env | None) -> list[str]:
        """What a text can be, each once."""
        if isinstance(said, str):
            return [said]
        self._left -= 1
        if self._left < 0:
            return [ANY]
        kind, parts = said[0], said[1:]
        if kind == "joined":
            return _some(_together(one) for one in product(*(_as_a_part(self._read(part, env)) for part in parts)))
        if kind == "either":
            return _some(text for part in parts for text in self._read(part, env))
        if kind == "changed":
            return [_CHANGED + text for text in _as_a_part(self._read(parts[0], env))]
        if kind in _ABSENT:
            return [_ABSENT[kind]]
        if kind in _GOES_ON:
            lefts, right = self._read(parts[0], env), partial(self._read, parts[1], env)
            return _each(text for left in lefts for text in (right() if left in _GOES_ON[kind] else [left]))
        if kind == "field":
            return _some(self._of_field(str(parts[0]), str(parts[1]), env))
        if kind == "resolved":
            texts = [_as_a_part(self._read(part, env)) for part in parts]
            return _some(_resolved(*one) for one in product(*texts))
        if kind == "hole" and isinstance(parts[0], str):
            argument, _, key = parts[0].partition(".")
            of_key, of_all = [*parts[1:3], [], []][:2]
            if (found := self._put(parts[0], env)) is not None:
                default = of_key if key else of_all or of_key  # a parameter's default counts for ``undefined``, too
                is_left = {_NOTHING, _NOT_GIVEN} if default != [] else frozenset[str]()
                return _each(text for one in found for text in (self._read(default, env) if one in is_left else [one]))
            is_given = env is not None and any(str(at) == argument or str(at).startswith(f"{argument}.") for at, _ in env.given)
            default = of_key if is_given else of_all or of_key
            return self._read(default, env) if default != [] else [_NOT_GIVEN]
        inside = env.inside if env is not None else frozenset[str]()
        if kind == "result" and isinstance(parts[0], str) and parts[0] not in inside:
            inner = _Env([part for part in parts[1:] if isinstance(part, list)], env, inside | {parts[0]})
            return _some(text for one in self._texts.get(parts[0], [ANY]) for text in self._read(one, inner))
        return [ANY]

    def _of_field(self, reads: str, name: str, env: _Env | None) -> Iterator[str]:
        """What ``this.base`` can be in a method that stands in the class *reads*: what the class of the object gives it, or the nearest one
        that this extends. Where it can be an object of several classes, that of each."""
        how, of = self._this(env)
        if reads not in (of, *self._above(of)):
            how, of = "typed", reads
        inside = env.inside if env is not None else frozenset[str]()
        found: dict[str, None] = {}
        for one in [of] if how == "made" else [of, *self._below(of)]:
            key, line = f"{one}.{name}", (one, *self._above(one))
            if key in inside or any((self._mount + each, name) in self._set_outside for each in line):  # ``base = this.base``
                found[ANY] = None
                continue
            given = next((said for each in line if (said := self._fields.get(each, {}).get(name, [])) != []), ANY)
            found |= dict.fromkeys(self._read(given, _Env([["this", ["made", one]]], None, inside | {key})))
        yield from (text if text in _NO_TEXT else _APART + text for text in found) if len(found) > 1 else found

    def _this(self, env: _Env | None) -> tuple[str, str]:
        """How the class of the object is known that a method is called on, and which it is; "" for one that is not."""
        of = ""
        while env is not None:
            said = next((said for at, said in env.given if at == "this"), None)
            if not isinstance(said, list):
                return "", ""
            how, of = str(said[0]), str(said[1])
            if how != "same":
                return how, of
            env = env.outer
        return "typed", of

    def _above(self, name: str) -> list[str]:
        return self._reached(name, self._extends.above, self._lines[0])

    def _below(self, name: str) -> list[str]:
        return self._reached(name, self._extends.below, self._lines[1])

    def _reached(self, name: str, links: Mapping[str, list[str]], known: dict[str, list[str]]) -> list[str]:
        if name not in known:
            known[name] = [one.removeprefix(self._mount) for one in reached(self._mount + name, links)]
        return known[name]

    def _put(self, place: str, env: _Env | None) -> list[str] | None:
        """What a call put into a place, ``0`` or ``1.method``; None where it gives nothing there."""
        if env is None:
            return [_OPEN]
        argument, _, key = place.partition(".")
        for at, said in reversed(env.given):
            if at == "*":
                return [ANY]
            if at == place:
                return self._read(said, env.outer)
            if key and at in (argument, f"{argument}.*"):  # the object comes from somewhere: from a parameter there, or nobody knows
                if not isinstance(said, list) or said[0] != "hole":
                    return [ANY]
                if (found := self._put(f"{said[1]}.{key}", env.outer)) is not None or at == argument:
                    return found
        return None


_ABSENT = {"nothing": _NOTHING, "null": _NULL}
_GOES_ON = {
    "else": _NO_TEXT,
    "or": _NO_TEXT | {""},
}  # https://tc39.es/ecma262/#sec-binary-logical-operators: for which of the left the right counts


def _as_a_part(texts: list[str]) -> list[str]:
    """What stands of these in a longer text. ``undefined`` in it is no address that anybody means: the others count, and where there are none it is not
    known. A parameter that is left out adds nothing."""
    there = ["" if text == _NOT_GIVEN else text for text in texts if text not in (_NOTHING, _NULL)]
    return there or [ANY]


def _each(texts: Iterator[str]) -> list[str]:
    """The first ones, each once."""
    return list(islice(dict.fromkeys(texts), _MOST_WAYS))


def _some(texts: Iterator[str]) -> list[str]:
    """The same for what is put together: of ``${base}/${path}`` where nothing is known of either nothing is known."""
    return _each(ANY if ANY in text and not text.strip(f"{ANY}{_CHANGED}/") else text for text in texts)


def _fullest(ways: list[Way]) -> list[Way]:
    """Those that are no vaguer form of another one: ``/orders`` and ``${base}/orders`` say less than ``${base}/api/orders``."""
    found: list[tuple[list[str], Way]] = []
    for way in sorted(ways, key=lambda way: -len(way.address.replace(ANY, ""))):
        parts = [part for part in _path_of(way.address).split("/") if part]
        while parts and not parts[0].strip(ANY):
            parts.pop(0)
        is_vaguer = any(way.method == other.method and parts == there[len(there) - len(parts) :] for there, other in found)
        if not is_vaguer or way.apart or (way.is_open and not parts):  # ``if (!url) url = "/orders"``: all of it is the caller's, or that
            found.append((parts, way))
    return [way for _, way in found]


def _resolved(path: str, base: str = "") -> str:
    """``new URL(path, base)`` (RFC 3986, section 5.2), as far as the texts say it."""
    server = re.match(r"(?:https?:)?//[^/?#]*", base)
    if not base or re.match(r"(?:https?:)?//", path):
        return path
    if path.startswith("/"):  # the path is all that is there, on a server that is not known
        return (server[0] if server is not None else _CHANGED) + path
    return base[: base.rfind("/") + 1] + path if "/" in base[len(server[0]) if server is not None else 0 :] else f"{base}/{path}"


def _path_of(address: str) -> str:
    return re.split(r"[?#]", address, maxsplit=1)[0]


def _together(parts: Iterable[str]) -> str:
    """One behind the other: a base that ends with a "/" and a path that begins with one have it once, as clients join them."""
    text = ""
    for part in parts:
        text += part[1:] if text.endswith("/") and not text.endswith("//") and part.startswith("/") else part
    return text


def _way(method: str, address: str) -> Way:
    changed = _CHANGED in address
    text = address.replace(_CHANGED, "").replace(_APART, "").replace(_OPEN, ANY)
    if changed:  # as ``path.replace(/^\\/+/, "")`` behind a "/" that is written
        text = re.sub(r"(?<!:)/{2,}", "/", text)
    method, any_method = method.replace(_CHANGED, "").replace(_APART, "").replace(_OPEN, ANY), _OPEN in method
    return Way(method, text, changed, _OPEN in _path_of(address), any_method, _APART in address)
