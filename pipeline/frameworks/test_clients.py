"""Tests that request a route through a test client reach its handler.

``client.get("/orders/7")`` in a test runs ``get_order`` as surely as a direct call, but the graph had no edge for it:
a route handler showed no caller and no test, so ``tests-for`` and a review's evidence said "no test reaches" code its
tests run on every request. This step adds a CALLS edge (``resolution_tier`` ``"test_client"``) from the test to each
handler the request reaches, matched against the Endpoint table the framework plug-ins built, whose paths already
hold ``APIRouter`` prefixes, ``include_router`` prefixes and blueprint ``url_prefix``.

A request counts when, in a test file:

- the call is ``<client>.get / post / put / patch / delete / head / options(path, ...)``, where ``<client>`` is a name
  that says client (``client``, ``self.client``, ``api_client``), a name bound to ``TestClient(...)``,
  ``AsyncClient(...)``, ``Client(...)``, ``APIClient(...)`` or ``app.test_client()`` in the same function or at module
  level, or such a call itself;
- the path is a string this pass can read: a literal, a constant (here or imported, ``settings.API_PREFIX`` too), an
  f-string or ``+`` of them, or a local name assigned one earlier in the same function. A part it cannot read
  (``{order.id}``) stands for any text within one segment. A full URL counts only for a test host
  (``http://testserver/orders``);
- or the path is built from a route name: ``reverse("orders:detail")`` / ``reverse_lazy`` (Django: the ``name=`` of
  a ``path()``, under its URLconf's ``app_name``), ``url_for("cart.remove")`` (Flask) or
  ``app.url_path_for("read_item")`` (FastAPI, Starlette), with a literal or constant name, directly or through a
  local name. The full name is looked up first, then its last part (``remove``), which a handler's function name has.

Matching: segments align one to one (a trailing ``/`` and the query string are ignored); a route whose prefix
the plug-in could not read (``prefix_dynamic``) aligns with the request's last segments, below any full fit. A written segment equal to
the route's scores above one in a parameter's place, which scores above a computed part on a fixed segment, so
``/orders/recent`` reaches ``/orders/recent`` and not ``/orders/{id}``. Routes of the request's method win over routes
of any method. When the best match names several handlers (one path in several apps), those declared in a module the
test file imports win; more than ``_MAX_HANDLERS`` left means the request adds nothing. Production code is never
linked: there, ``client.get("/x")`` usually calls another service.

Every build replaces all these edges, so an incremental build keeps none to a route that moved or went away.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.dead_code import is_test_path
from pipeline.frameworks import pyast
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pyindex import PyIndex, py_index

TIER = "test_client"
_VERBS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
_CLIENT_MAKERS = frozenset({"TestClient", "AsyncClient", "Client", "APIClient", "test_client"})
_BY_NAME = frozenset({"reverse", "reverse_lazy", "url_for", "url_path_for"})  # a path built from a route name
_TEST_HOSTS = frozenset({"testserver", "test", "localhost", "127.0.0.1"})
_REQUEST = re.compile(rb"\.(?:get|post|put|patch|delete|head|options)\(")
_ANY = "\0"  # a part of the requested path the test computes
_MAX_HANDLERS = 3


@dataclass(frozen=True)
class _Route:
    method: str  # "GET", ... or "ANY"
    parts: tuple[str, ...]  # the canonical path's segments; "{name}" is a parameter
    handler: str
    file: str  # the handler's module (one Endpoint may serve the same path for several apps)
    names: frozenset[str] = frozenset()  # what reverse() / url_for() / url_path_for() may call the route
    open_prefix: bool = False  # a prefix the plug-in could not read is missing from parts (prefix_dynamic)


def link_test_clients(graph: KnowledgeGraph, ctx: FrameworkCtx) -> int:
    """Replace every test-client CALLS edge with those the current routes and tests give; return how many."""
    graph.remove_edges([e for e in graph.get_edges(EdgeType.CALLS) if (e.metadata or {}).get("resolution_tier") == TIER])
    routes = _routes(graph)
    if not routes:
        return 0
    idx, added, by_length = py_index(ctx), 0, _by_length(routes)
    for fp, root in _requesting_files(ctx, idx):
        for edge in _TestFile(ctx, idx, fp, root, routes, by_length).edges():
            graph.add_edge(edge)
            added += 1
    return added


def _requesting_files(ctx: FrameworkCtx, idx: PyIndex) -> Iterator[tuple[str, Any]]:
    """(file, parse tree) of each test file that may make a test-client request, by a byte scan before any parse."""
    for fp in ctx.files("python"):
        src = ctx.source(fp) if is_test_path(fp) else None
        root = idx.tree(fp) if src and b"lient" in src and _REQUEST.search(src) else None
        if root is not None:
            yield fp, root


def _routes(graph: KnowledgeGraph) -> list[_Route]:
    """Every Python route and its handler, from the Endpoints and their ROUTES_TO edges."""
    out = []
    for edge in graph.get_edges(EdgeType.ROUTES_TO):
        ep, handler = graph.get_node(edge.source_id), graph.get_node(edge.target_id)
        if ep is None or handler is None or ep.kind != NodeKind.ENDPOINT or not handler.file_path.endswith(".py"):
            continue
        method, _, path = ep.id.removeprefix("endpoint:").partition(":")
        if method != "WS":
            dynamic = bool((ep.metadata or {}).get("prefix_dynamic"))
            out.append(_Route(method, _parts(path), handler.id, handler.file_path, _names(ep, handler), dynamic))
    return out


def _names(ep: Node, handler: Node) -> frozenset[str]:
    """The handler's function name, and a Django route's ``name=`` alone and under its namespace."""
    meta = ep.metadata or {}
    name, namespace = meta.get("url_name"), meta.get("url_namespace")
    found = {handler.name, name, f"{namespace}:{name}" if name and namespace else None}
    return frozenset(str(n) for n in found if n)


def _parts(path: str) -> tuple[str, ...]:
    """A path's segments, without the query string, the fragment and empty segments."""
    return tuple(p for p in re.split(r"[?#]", path, maxsplit=1)[0].split("/") if p)


class _TestFile:
    """One test file's requests, each tied to the test function or method that makes it."""

    def __init__(
        self, ctx: FrameworkCtx, idx: PyIndex, fp: str, root: Any, routes: list[_Route], by_length: dict[int | None, list[_Route]]
    ) -> None:
        self.ctx, self.idx, self.fp, self.root, self.routes, self.by_length = ctx, idx, fp, root, routes, by_length
        self.defs = [d for d in pyast.iter_definitions(self.root) if d.kind == "function"]
        self._imported: set[str] | None = None

    def edges(self) -> Iterator[Edge]:
        seen: set[tuple[str, str]] = set()
        for node in pyast.walk(self.root, frozenset({"call"})):
            request = self._request(node)
            owner = self._owner(node) if request is not None else None
            if request is None or owner is None:
                continue
            method, path, name = request
            handlers = self._handlers(method, path, name)
            asked = path.replace(_ANY, "{}") if path is not None else f"name {name}"
            for handler in handlers:
                if (owner.id, handler) not in seen:
                    seen.add((owner.id, handler))
                    yield _edge(owner.id, handler, node, f"{method} {asked}", len(handlers))

    def _request(self, node: Any) -> tuple[str, str | None, str | None] | None:
        """(METHOD, path, route name) of a test-client request, one of the two known; None for any other call."""
        fn = node.child_by_field_name("function")
        call = pyast.as_call(node)
        if call is None or fn is None or fn.type != "attribute":
            return None
        verb = pyast.txt(fn.child_by_field_name("attribute"))
        if verb not in _VERBS or not self._is_client(fn.child_by_field_name("object"), node):
            return None
        arg = call.arg(0, "url") or call.kwargs.get("path")
        path = self._path(arg, node)
        name = self._route_name(arg, node, 3) if path is None else None
        return (verb.upper(), path, name) if path is not None or name is not None else None

    def _route_name(self, node: Any, at: Any, depth: int) -> str | None:
        """The route name a request's path is built from (``reverse("orders:detail")``), directly or through a
        local name."""
        if node is None or depth < 0:
            return None
        if node.type == "identifier":
            return self._route_name(self._local_value(pyast.txt(node), at), at, depth - 1)
        call = pyast.as_call(node)
        if call is None or (call.func or "").rsplit(".", 1)[-1] not in _BY_NAME:
            return None
        return self.idx.const_str(self.fp, call.arg(0, "viewname"))

    def _is_client(self, receiver: Any, at: Any) -> bool:
        if receiver is None:
            return False
        made = pyast.as_call(receiver)
        if made is not None:
            return (made.func or "").rsplit(".", 1)[-1] in _CLIENT_MAKERS
        name = pyast.dotted(receiver)
        return name is not None and ("client" in name.rsplit(".", 1)[-1].lower() or name in self._client_names(at))

    def _client_names(self, at: Any) -> set[str]:
        """Names bound to a new test client in the function around *at* (``with TestClient(app) as c``) or at
        module level."""
        scope = self._enclosing_def(at)
        found = list(_bindings(scope.node)) if scope is not None else []
        found += [(name, value) for name, value, _ in pyast.module_assignments(self.root)]
        return {name for name, value in found if (pyast.as_call(value) is not None and self._is_client(value, at))}

    def _path(self, arg: Any, at: Any) -> str | None:
        """The path a request names, with _ANY for each part the test computes; None when it is no path of this
        app (another host, or nothing readable before the first segment)."""
        text = self._template(arg, at, 3)
        if text is not None and text.startswith(("http://", "https://")):
            url = urlsplit(text)
            text = (url.path or "/") if url.hostname in _TEST_HOSTS else None
        if text is None or not text.startswith("/"):
            return None
        parts = _parts(text)
        return text if not parts or any(_ANY not in p for p in parts) else None

    def _template(self, node: Any, at: Any, depth: int) -> str | None:
        if node is None or depth < 0:
            return None
        known = self.idx.const_str(self.fp, node)
        if known is not None:
            return known
        read = {"string": self._fstring, "binary_operator": self._concat, "identifier": self._named}.get(node.type)
        return read(node, at, depth) if read is not None else None

    def _fstring(self, node: Any, at: Any, depth: int) -> str:
        """An f-string with a part the test computes."""
        return "".join(self._piece(c) for c in node.children if c.type in ("string_content", "interpolation"))

    def _concat(self, node: Any, at: Any, depth: int) -> str | None:
        """``"/orders/" + str(order_id)``."""
        if pyast.txt(node.child_by_field_name("operator")) != "+":
            return None
        left = self._template(node.child_by_field_name("left"), at, depth - 1)
        right = self._template(node.child_by_field_name("right"), at, depth - 1)
        return (left or _ANY) + (right or _ANY)

    def _named(self, node: Any, at: Any, depth: int) -> str | None:
        """A local name: the value assigned to it earlier in the function."""
        return self._template(self._local_value(pyast.txt(node), at), at, depth - 1)

    def _piece(self, child: Any) -> str:
        if child.type == "string_content":
            return pyast.txt(child)
        expr = next((c for c in child.named_children if c.type not in ("format_specifier", "type_conversion")), None)
        return self.idx.const_str(self.fp, expr) or _ANY

    def _local_value(self, name: str, at: Any) -> Any | None:
        """The value last assigned to *name* in the function around *at*, before *at*."""
        scope = self._enclosing_def(at)
        values = [v for n, v in _bindings(scope.node) if n == name and v.end_byte <= at.start_byte] if scope else []
        return values[-1] if values else None

    def _enclosing_def(self, at: Any) -> pyast.Definition | None:
        """The innermost function or method the parser indexed that holds *at*."""
        return pyast.innermost(self.defs, at)

    def _owner(self, at: Any) -> Node | None:
        scope = self._enclosing_def(at)
        return self.ctx.symbol(self.fp, scope.local) if scope is not None else None

    def _handlers(self, method: str, path: str | None, name: str | None) -> list[str]:
        """The handlers the best-fitting routes name (see the module doc)."""
        found = _best(self.by_length, method, _parts(path)) if path is not None else _by_name(self.routes, method, name or "")
        if len({r.handler for r in found}) > 1:
            found = [r for r in found if r.file in self._imported_files()] or found
        handlers = sorted({r.handler for r in found})
        return handlers if len(handlers) <= _MAX_HANDLERS else []

    def _imported_files(self) -> set[str]:
        """The repository modules this test file imports."""
        if self._imported is None:
            refs = self.idx.imports(self.fp).values()
            found = {self.ctx.py_module_file(r.module, self.fp) for r in refs}
            found |= {self.ctx.py_module_file(f"{r.module}.{r.attr}", self.fp) for r in refs if r.attr}
            self._imported = {f for f in found if f is not None}
        return self._imported


def _by_name(routes: list[_Route], method: str, name: str) -> list[_Route]:
    """The routes a route name names: by the full name (``orders:detail``), else by its last part (``remove`` of
    ``cart.remove``); routes of the request's method before routes of any method."""
    for want in dict.fromkeys((name, re.split(r"[.:]", name)[-1])):
        fits = [r for r in routes if want in r.names and r.method in (method, "ANY")]
        if fits:
            return [r for r in fits if r.method == method] or fits
    return []


def _by_length(routes: list[_Route]) -> dict[int | None, list[_Route]]:
    """The routes by how many segments a request must have to fit one; None: those with an unread prefix, which fit
    longer requests too."""
    out: dict[int | None, list[_Route]] = {}
    for route in routes:
        out.setdefault(None if route.open_prefix else len(route.parts), []).append(route)
    return out


def _best(by_length: dict[int | None, list[_Route]], method: str, asked: tuple[str, ...]) -> list[_Route]:
    """The routes that fit a request best (none when none fits)."""
    routes = [*by_length.get(len(asked), ()), *by_length.get(None, ())]
    scored = [(s, r) for r in routes if (s := _score(r, method, asked)) is not None]
    best = max((s for s, _ in scored), default=None)
    return [r for s, r in scored if s == best]


def _score(route: _Route, method: str, asked: tuple[str, ...]) -> int | None:
    """How well a request fits a route: per segment 4 for the route's own text, 2 for a parameter's place, 0 for a
    computed part on fixed text; +1 for the request's own method. A route whose prefix could not be read fits a
    request's last segments, 1 lower than a full fit. None when they do not fit."""
    extra = len(asked) - len(route.parts)
    if route.method not in (method, "ANY") or extra < 0 or (extra > 0 and not route.open_prefix):
        return None
    total = (1 if route.method == method else 0) - (1 if extra else 0)
    for want, got in zip(route.parts, asked[extra:]):
        fit = _segment(want, got)
        if fit is None:
            return None
        total += fit
    return total


def _segment(want: str, got: str) -> int | None:
    if "{" in want:
        pattern = re.sub(r"\\\{[^}]*\\\}", "[^/]+", re.escape(want))
        return 2 if _ANY in got or re.fullmatch(pattern, got) else None
    if _ANY not in got:
        return 4 if want == got else None
    return 0 if re.fullmatch(".+".join(re.escape(p) for p in got.split(_ANY)), want) else None


def _bindings(node: Any) -> Iterator[tuple[str, Any]]:
    """(name, value) for each ``name = value`` and ``with value as name`` in *node*, nested ones too."""
    for n in pyast.walk(node, frozenset({"assignment", "as_pattern"})):
        target, value = _bound(n)
        if target is not None and target.type == "identifier" and value is not None:
            yield pyast.txt(target), value


def _bound(node: Any) -> tuple[Any | None, Any | None]:
    if node.type == "assignment":
        return node.child_by_field_name("left"), node.child_by_field_name("right")
    alias = node.child_by_field_name("alias")
    target = next((c for c in alias.named_children), None) if alias is not None else None
    return target, next((c for c in node.named_children if c is not alias), None)


def _edge(test: str, handler: str, call: Any, request: str, candidates: int) -> Edge:
    line = call.start_point[0] + 1
    return Edge(
        source_id=test,
        target_id=handler,
        type=EdgeType.CALLS,
        confidence=0.9 if candidates == 1 else 0.6,
        metadata={
            "call_line": line,
            "source_line": line,
            "resolution_tier": TIER,
            "call_type": TIER,
            "is_method": True,
            "arg_count": len(call.child_by_field_name("arguments").named_children),
            "request": request,
        },
    )
