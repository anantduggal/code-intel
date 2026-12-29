"""The HTTP requests of the TypeScript and JavaScript code, and the routes they reach.

The call tracer finds the requests (:mod:`pipeline.languages.ts_requests`). Here each becomes an APICall node, and is
matched with the Endpoint nodes the framework plug-ins made: a CALLS_ENDPOINT link from the request to the route, and a
CALLS link from the function that sends it to the route's handler, as tests that request a route have it.
"""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from functools import cache, cached_property, partial
from types import MappingProxyType
from typing import Any

from code_intel.constants import (
    ASKED_OF_SETTINGS,
    BASES_GIVEN,
    GIVEN,
    INSIDE,
    LOADED_BY_TESTS,
    LOADS,
    OBJECTS_READ,
    SENDS,
    SET_BASES,
    UNLISTED_CLIENTS,
    UNREAD_REQUESTS,
    EdgeType,
    NodeKind,
)
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.frameworks.route_match import ANY, Route, RouteTable, SegmentScore, path_parts, segment_score
from pipeline.languages.http_clients import VERBS
from pipeline.of_tests import FilesOfTests
from pipeline.own_clients import Leads, OwnRequest, Way, own_requests
from pipeline.ts_files import ts_mount

logger = logging.getLogger(__name__)

TIER = "request"  # of the CALLS links drawn here
THROUGH = "through"  # the function of the project that sends a request for the call that is noted

_NOTES = (UNLISTED_CLIENTS, SET_BASES, INSIDE, LOADS, GIVEN, ASKED_OF_SETTINGS, BASES_GIVEN, UNREAD_REQUESTS, OBJECTS_READ)
OF_REQUESTS = (OBJECTS_READ, UNREAD_REQUESTS)  # those that go with the requests of a file, which such an edit can change as well
ASKED_ANEW = (GIVEN, ASKED_OF_SETTINGS)  # those that an edit in another file can change (`ts_given.Given.finish`)
_COMPUTED = ":param"  # a computed part of an address, as url_path shows it
ADDRESS_STARTS = ("/", "http://", "https://")
_HOST_RE = re.compile(r"(?:https?:)?//([^/?#]*)")
_LOOPBACK = frozenset({"localhost", "127.0.0.1", "[::1]"})  # this machine (RFC 6761, 6.3): which service, the port says at best
_MAX_POSSIBLE = 3  # routes that a call may reach; more say nothing
_POSSIBLE = 0.6


@dataclass(frozen=True)
class Address:
    """What the source says of a request's address."""

    path: str  # leading "/", no query string, _COMPUTED for each computed part
    host: str | None = None  # the host it names: another server
    open_start: bool = False  # what stands before the path is not known: a base address, a prefix, a service of this machine
    computed: bool = False  # a part of the path is computed

    @classmethod
    def read(cls, text: str) -> Address:
        """The address in *text*, where ANY stands for each computed part."""
        named = _HOST_RE.match(text)
        host = named.group(1) if named else None
        rest = text[named.end() :] if named else text
        path = re.split(r"[?#]", rest, maxsplit=1)[0]
        name = re.sub(r":[^:\]]*$", "", host) if host is not None else ""  # `${host}:8080` is unread, `${shop}.example` names one
        unread_host = host is not None and (set(name) == {ANY} or name in _LOOPBACK)
        open_start = unread_host or (host is None and path.startswith(ANY))
        path = path.lstrip(ANY) or (ANY if open_start and not named else "")
        path = path if path.startswith("/") else "/" + path
        shown = None if open_start or host is None else host.replace(ANY, _COMPUTED)
        return cls(path.replace(ANY, _COMPUTED), shown, open_start, ANY in path)


def may_be_address(text: str) -> bool:
    """Whether a text can be an address: some of it is written in the code, and it is no sentence. An address has no spaces
    (RFC 3986, section 2); one that starts as an address does is taken with them, as browsers take it."""
    return bool(text.strip(ANY)) and (text.startswith(ADDRESS_STARTS) or not any(c.isspace() for c in text))


def joined(base: str, path: str, resolved: bool = False) -> str:
    """An address behind its base address: appended to it, or *resolved* against it (RFC 3986, section 5.2)."""
    if not base or base == ANY:
        return base + path
    if not resolved:
        return f"{base.rstrip('/')}/{path.lstrip('/')}"
    named = _HOST_RE.match(base)
    server = named.group() if named else ANY if base.startswith(ANY) else ""
    folder = base[len(server) : base.rfind("/") + 1] or ("/" if server else "")
    return server + path if path.startswith("/") else server + folder + path


@dataclass(frozen=True)
class Request:
    """One request that the code sends."""

    method: str  # "GET", ...; "ANY" where the code does not say it
    address: Address
    file: str  # the graph path of the file
    line: int
    column: int  # requests on one line may differ in their host only
    caller: str  # the id of the function that sends it, or of the file
    settable: tuple[str, ...] = ()  # the clients whose base address, set later, would be this request's
    unsure: tuple[str, ...] = ()  # "address", "method": it is read from an object that may hold another one when the request is sent


def place_requests(
    graph: KnowledgeGraph,
    files: Collection[str] | None,
    requests: Iterable[Request],
    notes: Mapping[str, Mapping[str, object]] = MappingProxyType({}),
) -> None:
    """Make the APICall nodes of *files* (None: of all) exactly *requests*. *notes* is what each File node has to say of its
    file, by the keys in ``_NOTES``: file -> value."""
    put_requests(graph, files, requests)
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and (files is None or node.file_path in files):
            _put_notes(node, {key: notes[key][node.file_path] for key in _NOTES if node.file_path in notes.get(key, ())})


def put_requests(graph: KnowledgeGraph, files: Collection[str] | None, requests: Iterable[Request]) -> None:
    """The nodes alone: what else the files have to say stays."""
    graph.remove_nodes({n.id for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL and (files is None or n.file_path in files)})
    for request in requests:
        if files is None or request.file in files:
            graph.add_node(_node(request, built_in=ts_mount(graph)))


def put_notes(node: Node, notes: Mapping[str, object]) -> None:
    """Gives a File node these notes in place of those it has by their keys, None: none, and leaves the others."""
    held = {k: v for k, v in (node.metadata or {}).items() if k in _NOTES and k not in notes}
    _put_notes(node, {**held, **{k: v for k, v in notes.items() if v is not None}})


def _put_notes(node: Node, notes: Mapping[str, object]) -> None:
    kept = {k: v for k, v in (node.metadata or {}).items() if k not in _NOTES}
    kept |= {key: notes[key] for key in _NOTES if key in notes}
    node.metadata = kept if kept or node.metadata else node.metadata


def _node(request: Request, *, built_in: str = "") -> Node:
    """Its id is without the folder that the files are *built_in*."""
    address = request.address
    metadata: dict[str, object] = {
        "http_method": request.method,
        "url_path": address.path,
        "url_type": "template" if address.computed else "static",
        # without the file's path: a graph that is joined to another moves the path, not what stands in metadata
        "caller": request.caller.removeprefix(request.file + ":"),
        "func_name": request.caller.removeprefix(request.file + ":").rsplit(":", 1)[0],
    }
    if address.host is not None:
        metadata["host"] = address.host
    if address.open_start:
        metadata["open_start"] = True
    if request.settable:
        metadata["settable"] = list(request.settable)
    if request.unsure:
        metadata["unsure"] = list(request.unsure)
    return Node(
        id=f"apicall:{request.method}:{address.path}:{request.file.removeprefix(built_in)}:{request.line}:{request.column}",
        name=f"{request.method} {address.host or ''}{address.path}",
        kind=NodeKind.API_CALL,
        file_path=request.file,
        start_line=request.line,
        metadata=metadata,
    )


def _own_node(own: OwnRequest) -> Node:
    """The request of a call of a function of the project that sends it."""
    call, sent = own.call, own.sent
    unsure = tuple(sorted({*sent["unsure"], *(("address",) if own.unsure else ())}))
    place = (own.file, call["line"], call["column"], f"{own.file.removesuffix(own.call['owner'].partition(':')[0])}{call['owner']}")
    node = _node(Request(_verb(own.way.method), Address.read(own.way.address), *place, tuple(sent["settable"]), unsure))
    node.metadata = {**(node.metadata or {}), THROUGH: call["function"].partition(":")[2].rsplit(":", 1)[0]}
    return node


def _verb(text: str) -> str:
    """A method that a text says; the default of ``fetch`` where there is none."""
    return VERBS.get(text.lower(), "ANY") if text else "GET"


@dataclass(frozen=True)
class _Endpoint(Route):
    id: str


def unlink_requests(graph: KnowledgeGraph) -> None:
    """Take out every link that :func:`match_api_calls` drew. An update does it before it asks which files depend on a changed one:
    a function that sends a request does not have to be read again because the handler's file changed."""
    graph.remove_edges(graph.get_edges(EdgeType.CALLS_ENDPOINT))
    graph.remove_edges([e for e in graph.get_edges(EdgeType.CALLS) if (e.metadata or {}).get("resolution_tier") == TIER])


def match_api_calls(graph: KnowledgeGraph) -> int:
    """Link every request of *graph* to the routes it reaches, and its function to their handlers; mark it ``matched`` or not;
    returns the number of routes reached. A request that names another host has neither link nor mark. No file is read, so
    an update does this for all requests: a route can come, move or go while its callers stay."""
    unlink_requests(graph)
    graph.remove_nodes({n.id for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL and (n.metadata or {}).get(THROUGH)})
    if not any(n.kind == NodeKind.API_CALL or SENDS in (n.metadata or {}) for n in graph.iter_nodes()):
        return 0
    servers = _Servers(graph)
    paths = {route.id: route.parts for route in _endpoints(graph.iter_nodes())}
    own = own_requests(graph, cache(servers.leads))  # callers can lead to the same method and address by several paths
    changed = set[str]()
    for request in own.found:
        if may_be_address(request.way.address):
            graph.add_node(node := _own_node(request))
            changed |= {node.id} if request.changed or "address" in request.sent["unsure"] else set()
    calls = [n for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL and "host" not in (n.metadata or {})]
    if not calls:
        return 0
    calls.sort(key=lambda n: (n.file_path, n.start_line or 0, n.id))  # of requests that are as sure, a function's link names the first
    files = {n.file_path: n for n in graph.iter_nodes() if n.kind == NodeKind.FILE}
    # what a test sets counts for tests only
    by_any, by_app = (
        {client for file in files.values() if tests or not file.is_test for client in (file.metadata or {}).get(SET_BASES, ())}
        for tests in (True, False)
    )
    links: list[Edge] = []
    runs: dict[tuple[str, str], Edge] = {}
    for node in calls:
        call = {key: value for key, value in (node.metadata or {}).items() if key != "matched"}
        address = _address(node, by_any if (sender := files.get(node.file_path)) is not None and sender.is_test else by_app)
        # ``fetch(`/api/${path}`)`` in a function whose callers say the path: each of them is a request, and this is none by itself
        is_passed_on = THROUGH not in call and (node.file_path, node.start_line, int(node.id.rpartition(":")[2])) in own.passed_on
        found = servers.answer(node.file_path, call, address) if address.host is None and not is_passed_on else []
        if node.id in changed and len({paths[endpoint] for endpoint, *_ in found}) > 1:
            found = []  # a function of the project does something unknown to the address
        node.metadata = {**call, "matched": bool(found)} if address.host is None else call
        for endpoint, sure, handlers, _ in found:
            links.append(Edge(source_id=node.id, target_id=endpoint, type=EdgeType.CALLS_ENDPOINT, confidence=sure))
            for handler, certain in _handlers(node, list(handlers), sure, address.open_start, files):
                certain = min(certain, handlers[handler])
                edge = _runs(node, handler, certain)
                known = runs.get((edge.source_id, handler))
                if edge.source_id != handler and (known is None or known.confidence < certain):
                    runs[edge.source_id, handler] = edge
    for link in [*links, *runs.values()]:
        graph.add_edge(link)
    return len(links)


_Answer = tuple[str, float, Mapping[str, float], bool]  # a route, confidence, handlers with confidence, and whether literal text fits


class _Routes:
    """Routes that can answer a request, each with its handlers and how sure each is one."""

    def __init__(self, score_segment: SegmentScore, *others: _Routes) -> None:
        self._score_segment = score_segment
        self.endpoints: dict[str, _Endpoint] = {}
        self.handlers: dict[str, dict[str, float]] = defaultdict(dict)
        for other in others:
            self.endpoints |= other.endpoints
            for endpoint, handlers in other.handlers.items():
                self.handlers[endpoint] |= handlers

    @cached_property
    def table(self) -> RouteTable[_Endpoint]:
        return RouteTable(self.endpoints.values(), score_segment=self._score_segment)

    def reached(self, call: Mapping[str, Any], address: Address, *, sure: bool = True) -> list[_Answer]:
        found = _reached(self.table, call["http_method"], address, sure)
        if unsure := call.get("unsure", ()):  # what the code says stays possible, and beside it the routes of the other methods
            others = _reached(self.table, "ANY", address) if "method" in unsure else []
            found = [
                (endpoint, _POSSIBLE, own_text)
                for endpoint, own_text in dict.fromkeys((endpoint, own_text) for endpoint, _, own_text in [*found, *others])
            ]
        return [(endpoint, certain, self.handlers[endpoint], own_text) for endpoint, certain, own_text in found]


class _Servers:
    """Who answers a request. A file asks first what it loads itself of the servers that tests have. Everybody else asks the application, then a
    server that tests alone load, which may be one in place of the real one, and last what stands in a test."""

    def __init__(self, graph: KnowledgeGraph) -> None:
        nodes = {n.id: n for n in graph.iter_nodes() if n.kind == NodeKind.ENDPOINT}
        endpoints = {endpoint.id: endpoint for endpoint in _endpoints(nodes.values())}
        handlers: dict[str, list[Edge]] = defaultdict(list)
        for edge in graph.get_edges(EdgeType.ROUTES_TO):
            handlers[edge.source_id].append(edge)
        files = FilesOfTests(graph)
        self._routes = partial(_Routes, cache(segment_score))  # all the tables belong to this matching pass
        self._application, self._perhaps, self._of_tests, self._shown = (self._routes() for _ in range(4))
        self._served: dict[str, _Routes] = defaultdict(self._routes)  # by the file that serves them
        self._own: dict[frozenset[str], _Routes] = {}
        for i, endpoint in endpoints.items():
            node, links = nodes[i], handlers[i]
            for edge in links or [None]:
                noted = (node if edge is None else edge).metadata or {}
                file = node.file_path if edge is None or len(links) == 1 else edge.target_id.partition(":")[0]
                for routes in self._places(noted.get(LOADED_BY_TESTS, ()), file, files):
                    routes.endpoints[i] = endpoint
                    if edge is not None:
                        routes.handlers[i][edge.target_id] = edge.confidence
        self._loads: dict[str, set[str]] = defaultdict(set)  # file -> those of _served that it loads
        for served in self._served:
            for file in files.that_load(served) & files.tests:
                self._loads[file].add(served)
        self._tests = files.tests

    def _places(self, servers: Sequence[str], file: str, files: FilesOfTests) -> list[_Routes]:
        """*servers*: the files that serve a route, where tests alone load them; *file*: where the route stands, or its handler."""
        if not servers:
            return [self._application]
        served = [self._served[server] for server in servers]
        if not files.tests >= set(servers):
            return [self._perhaps, *served]
        # a test can show the way to a router of the application, whose own mount is not read
        return [self._of_tests, *([] if file in files.tests else [self._shown]), *served]

    def answer(self, file: str, call: Mapping[str, Any], address: Address) -> list[_Answer]:
        loads = frozenset(self._loads.get(file, ()))
        if loads and loads not in self._own:
            self._own[loads] = self._routes(*(self._served[one] for one in sorted(loads)))
        if loads and (own := self._own[loads].reached(call, address)):
            return own
        found = self._application.reached(call, address)
        if self._perhaps.endpoints and not any(own_text for _, _, _, own_text in found):
            found = self._or_better(found, self._with_perhaps.reached(call, address))
        if self._shown.endpoints:
            found = self._or_better(found, self._with_shown.reached(call, address, sure=False))
        if found or file in self._tests:  # a test never reaches the server of another one, which it does not load
            return found
        return self._of_tests.reached(call, address, sure=False)

    def leads(self, way: Way) -> Leads:
        """The routes that a request can lead to, whoever sends it: those of tests only where nobody else has one, so that a server which stands in
        for the real one neither hides its route nor makes two of one."""
        address = Address.read(way.address)
        asked = path_parts(address.path.replace(_COMPUTED, ANY))
        for routes in (self._application, self._with_perhaps, self._everybody) if address.host is None else ():
            if found := _routes(routes.table, _verb(way.method), address):
                ends = [zip(reversed(route.parts), reversed(asked), strict=False) for route, _, _ in found]
                surely = any(all(_in_place(want, got) for want, got in end) for end in ends)
                return Leads(frozenset(route.id for route, _, _ in found), surely)
        return Leads(frozenset(), surely=False)

    @staticmethod
    def _or_better(found: list[_Answer], best: list[_Answer]) -> list[_Answer]:
        """What was *found*, and the *best* with others beside it: where only others are among these, nothing is certain any more."""
        if not found:
            return best
        if not best or not {endpoint for endpoint, *_ in found}.isdisjoint(endpoint for endpoint, *_ in best):
            return found
        return [(endpoint, min(sure, _POSSIBLE), handlers, own_text) for endpoint, sure, handlers, own_text in [*found, *best]]

    @cached_property
    def _with_perhaps(self) -> _Routes:
        if not self._perhaps.endpoints:
            return self._application
        return self._routes(self._application, self._perhaps)

    @cached_property
    def _with_shown(self) -> _Routes:
        return self._routes(self._application, self._shown)

    @cached_property
    def _everybody(self) -> _Routes:
        if not self._of_tests.endpoints:
            return self._with_perhaps
        return self._routes(self._with_perhaps, self._of_tests)


def _app(file_path: str, files: Mapping[str, Node]) -> tuple[str | None, str]:
    """The app a file belongs to: its repository, and the folder of its package."""
    file = files.get(file_path)
    note = (file.metadata or {}) if file is not None else {}
    return note.get("repo"), file_path.removesuffix(note[INSIDE]) if INSIDE in note else ""


def _address(request: Node, changed: set[str]) -> Address:
    """A request's address. *changed*: the clients whose base address some file sets later. Which value a request finds there depends
    on what has run before it, so then the beginning is not known."""
    call = request.metadata or {}
    later = not changed.isdisjoint(call.get("settable", ()))
    return Address(call["url_path"], None, later or bool(call.get("open_start")), call["url_type"] == "template")


def _handlers(request: Node, handlers: list[str], sure: float, open_start: bool, files: Mapping[str, Node]) -> list[tuple[str, float]]:
    """The handlers a request runs, with how sure that is. A route is one node for all apps of the repository that have it.
    Its own app answers a request that names no other, so of several handlers the only one in the same package counts.
    Else each is possible, if they are few."""
    if len(handlers) < 2:
        return [(handler, sure) for handler in handlers]
    app = _app(request.file_path, files)
    # `${API_URL}/items` may well be another app: that is why the code names it
    own = [handler for handler in handlers if _app(handler.split(":")[0], files) == app] if not open_start else []
    if len(own) == 1:
        return [(own[0], sure)]
    several = own or handlers
    return [(handler, _POSSIBLE) for handler in several] if len(several) <= _MAX_POSSIBLE else []


def _runs(request: Node, handler: str, sure: float) -> Edge:
    """The function that sends a request runs the route's handler."""
    call = request.metadata or {}
    metadata = {
        "call_line": request.start_line,
        "source_line": request.start_line,
        "resolution_tier": TIER,
        "call_type": TIER,
        "language": "typescript",
        "request": f"{call['http_method']} {call['url_path']}",
    }
    return Edge(
        source_id=f"{request.file_path}:{call['caller']}", target_id=handler, type=EdgeType.CALLS, confidence=sure, metadata=metadata
    )


def _endpoints(nodes: Iterable[Node]) -> Iterator[_Endpoint]:
    for node in nodes:
        meta = node.metadata or {}
        if node.kind == NodeKind.ENDPOINT and meta.get("route_path") and meta.get("http_method", "WS") != "WS":
            method, open_prefix = meta["http_method"].upper(), bool(meta.get("prefix_dynamic"))
            yield _Endpoint(method, path_parts(meta["route_path"]), node.id, open_prefix=open_prefix)


def _reached(routes: RouteTable[_Endpoint], method: str, address: Address, sure: bool = True) -> list[tuple[str, float, bool]]:
    return [(route.id, certain, own_text) for route, certain, own_text in _routes(routes, method, address, sure)]


def _routes(routes: RouteTable[_Endpoint], method: str, address: Address, sure: bool = True) -> list[tuple[_Endpoint, float, bool]]:
    """The routes a call reaches, with how sure that is. One route is certain when all of the address is read and fits, each
    computed part in the place of a parameter. Else the call may reach the routes that fit best: then some of the route's
    own text has to be in the address, and too many such routes say nothing. So it is where the method is not known, and where
    the routes themselves are not *sure*."""
    asked = path_parts(address.path.replace(_COMPUTED, ANY))
    read = sure and not address.open_start and method != "ANY"
    if not read and all(ANY in part for part in asked):
        return []  # none of a route's own text can be in it
    best = routes.matches(method, asked, ends=address.open_start)
    if read and (only := best.routes(limit=1)):
        route, own_text = only[0]
        if not route.open_prefix and all(map(_in_place, route.parts, asked)):
            return [(route, 0.85 if address.computed else 0.95, own_text)]
    return [(route, _POSSIBLE, own_text) for route, own_text in best.routes(with_text_only=True, limit=_MAX_POSSIBLE)]


def _in_place(want: str, got: str) -> bool:
    """Whether what is computed in a segment stands exactly where the route has its parameters: ``${id}`` on ``{id}``, but
    not ``items${query}`` on ``{name}``."""
    return ANY not in got or re.sub(r"\{[^}]*\}", ANY, want) == got
