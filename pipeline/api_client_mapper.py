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
from types import MappingProxyType

from code_intel.constants import ASKED_OF_SETTINGS, GIVEN, INSIDE, LOADS, SET_BASES, UNLISTED_CLIENTS, UNREAD_REQUESTS, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.frameworks.route_match import ANY, OWN_TEXT, Route, RouteTable, path_parts, segment_score

logger = logging.getLogger(__name__)

TIER = "request"  # of the CALLS links drawn here

_NOTES = (UNLISTED_CLIENTS, SET_BASES, INSIDE, LOADS, GIVEN, ASKED_OF_SETTINGS, UNREAD_REQUESTS)
ASKED_ANEW = (GIVEN, ASKED_OF_SETTINGS)  # those that an edit in another file can change (`ts_given.Given.finish`)
_FRONTEND = "frontend/"  # where the TS stages put a frontend beside the repository
_COMPUTED = ":param"  # a computed part of an address, as url_path shows it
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
    graph.remove_nodes({n.id for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL and (files is None or n.file_path in files)})
    for request in requests:
        if files is None or request.file in files:
            graph.add_node(_node(request))
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and (files is None or node.file_path in files):
            _put_notes(node, {key: notes[key][node.file_path] for key in _NOTES if node.file_path in notes.get(key, ())})


def put_notes(node: Node, notes: Mapping[str, object]) -> None:
    """Gives a File node these notes in place of those it has by their keys, None: none, and leaves the others."""
    held = {k: v for k, v in (node.metadata or {}).items() if k in _NOTES and k not in notes}
    _put_notes(node, {**held, **{k: v for k, v in notes.items() if v is not None}})


def _put_notes(node: Node, notes: Mapping[str, object]) -> None:
    kept = {k: v for k, v in (node.metadata or {}).items() if k not in _NOTES}
    kept |= {key: notes[key] for key in _NOTES if key in notes}
    node.metadata = kept if kept or node.metadata else node.metadata


def _node(request: Request) -> Node:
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
        id=f"apicall:{request.method}:{address.path}:{request.file.removeprefix('frontend/')}:{request.line}:{request.column}",
        name=f"{request.method} {address.host or ''}{address.path}",
        kind=NodeKind.API_CALL,
        file_path=request.file,
        start_line=request.line,
        metadata=metadata,
    )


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
    calls = [n for n in graph.iter_nodes() if n.kind == NodeKind.API_CALL and "host" not in (n.metadata or {})]
    if not calls:
        return 0
    calls.sort(key=lambda n: (n.file_path, n.start_line or 0, n.id))  # of requests that are as sure, a function's link names the first
    routes = RouteTable(_endpoints(graph.iter_nodes()))
    handlers: dict[str, dict[str, float]] = defaultdict(dict)  # route -> its handlers, with how sure each is one
    for edge in graph.get_edges(EdgeType.ROUTES_TO):
        handlers[edge.source_id][edge.target_id] = edge.confidence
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
        found = _reached(routes, call["http_method"], address) if address.host is None else []
        if unsure := call.get("unsure", ()):  # what the code says stays possible, and beside it the routes of the other methods
            others = _reached(routes, "ANY", address) if "method" in unsure and address.host is None else []
            found = [(endpoint, _POSSIBLE) for endpoint in dict.fromkeys(endpoint for endpoint, _ in [*found, *others])]
        node.metadata = {**call, "matched": bool(found)} if address.host is None else call
        for endpoint, sure in found:
            links.append(Edge(source_id=node.id, target_id=endpoint, type=EdgeType.CALLS_ENDPOINT, confidence=sure))
            for handler, certain in _handlers(node, list(handlers[endpoint]), sure, address.open_start, files):
                certain = min(certain, handlers[endpoint][handler])
                edge = _runs(node, handler, certain)
                known = runs.get((edge.source_id, handler))
                if edge.source_id != handler and (known is None or known.confidence < certain):
                    runs[edge.source_id, handler] = edge
    for link in [*links, *runs.values()]:
        graph.add_edge(link)
    return len(links)


def _app(file_path: str, files: Mapping[str, Node]) -> tuple[str | None, str]:
    """The app a file belongs to: its repository, and the folder of its package."""
    file = files.get(file_path)
    note = (file.metadata or {}) if file is not None else {}
    folder = file_path.removesuffix(note[INSIDE]) if INSIDE in note else _FRONTEND if file_path.startswith(_FRONTEND) else ""
    return note.get("repo"), folder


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


def _reached(routes: RouteTable[_Endpoint], method: str, address: Address) -> list[tuple[str, float]]:
    """The routes a call reaches, with how sure that is. One route is certain when all of the address is read and fits, each
    computed part in the place of a parameter. Else the call may reach the routes that fit best: then some of the route's
    own text has to be in the address, and too many such routes say nothing. So it is where the method is not known."""
    asked = path_parts(address.path.replace(_COMPUTED, ANY))
    best = routes.best_ends(method, asked) if address.open_start else routes.best(method, asked)
    read = not address.open_start and method != "ANY"
    if len(best) == 1 and read and not best[0].open_prefix and all(map(_in_place, best[0].parts, asked)):
        return [(best[0].id, 0.85 if address.computed else 0.95)]
    possible = [route for route in best if OWN_TEXT in _fits(route, asked)]
    return [(route.id, _POSSIBLE) for route in possible] if len(possible) <= _MAX_POSSIBLE else []


def _in_place(want: str, got: str) -> bool:
    """Whether what is computed in a segment stands exactly where the route has its parameters: ``${id}`` on ``{id}``, but
    not ``items${query}`` on ``{name}``."""
    return ANY not in got or re.sub(r"\{[^}]*\}", ANY, want) == got


def _fits(route: Route, asked: Sequence[str]) -> list[int | None]:
    return [segment_score(want, got) for want, got in zip(reversed(route.parts), reversed(asked), strict=False)]
