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

Matching is :mod:`pipeline.frameworks.route_match`'s; a route whose prefix the plug-in could not read (``prefix_dynamic``)
aligns with the request's last segments, below any full fit. When the best match names several handlers (one path in several apps), those declared in a module the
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
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pyindex import PyIndex, py_index
from pipeline.frameworks.pynotes import PATH_DEPTH, Said
from pipeline.frameworks.route_match import ANY, Route, RouteTable, path_parts
from pipeline.languages.of_file import is_python

TIER = "test_client"
_TEST_HOSTS = frozenset({"testserver", "test", "localhost", "127.0.0.1"})
_MAX_HANDLERS = 3


@dataclass(frozen=True)
class _Route(Route):
    handler: str
    file: str  # the handler's module (one Endpoint may serve the same path for several apps)
    names: frozenset[str] = frozenset()  # what reverse() / url_for() / url_path_for() may call the route


def link_test_clients(graph: KnowledgeGraph, ctx: FrameworkCtx) -> int:
    """Replace every test-client CALLS edge with those the current routes and tests give; return how many."""
    graph.remove_edges([e for e in graph.get_edges(EdgeType.CALLS) if (e.metadata or {}).get("resolution_tier") == TIER])
    routes = _routes(graph)
    if not routes:
        return 0
    idx, added, table = py_index(ctx), 0, RouteTable(routes)
    for fp in ctx.files("python"):
        requests = idx.web(fp, "requests")
        for edge in _TestFile(ctx, idx, fp, table).edges(requests) if requests else ():
            graph.add_edge(edge)
            added += 1
    return added


def _routes(graph: KnowledgeGraph) -> list[_Route]:
    """Every Python route and its handler, from the Endpoints and their ROUTES_TO edges."""
    out = []
    for edge in graph.get_edges(EdgeType.ROUTES_TO):
        ep, handler = graph.get_node(edge.source_id), graph.get_node(edge.target_id)
        if ep is None or handler is None or ep.kind != NodeKind.ENDPOINT or not is_python(handler):
            continue
        method, _, path = ep.id.removeprefix("endpoint:").partition(":")
        if method != "WS":
            dynamic = bool((ep.metadata or {}).get("prefix_dynamic"))
            out.append(_Route(method, path_parts(path), handler.id, handler.file_path, _names(ep, handler), open_prefix=dynamic))
    return out


def _names(ep: Node, handler: Node) -> frozenset[str]:
    """The handler's function name, and a Django route's ``name=`` alone and under its namespace."""
    meta = ep.metadata or {}
    name, namespace = meta.get("url_name"), meta.get("url_namespace")
    found = {handler.name, name, f"{namespace}:{name}" if name and namespace else None}
    return frozenset(str(n) for n in found if n)


class _TestFile:
    """One test file's requests, each tied to the test function or method that makes it."""

    def __init__(self, ctx: FrameworkCtx, idx: PyIndex, fp: str, table: RouteTable[_Route]) -> None:
        self.ctx, self.idx, self.fp, self.table = ctx, idx, fp, table
        self._imported: set[str] | None = None

    def edges(self, requests: list[Any]) -> Iterator[Edge]:
        seen: set[tuple[str, str]] = set()
        for method, said, named, test, line, arguments in requests:
            path = self._path(said)
            name = self.idx.const_str(self.fp, named) if path is None else None
            owner = self.ctx.symbol(self.fp, test) if path is not None or name is not None else None
            if owner is None:
                continue
            handlers = self._handlers(method, path, name)
            asked = path.replace(ANY, "{}") if path is not None else f"name {name}"
            for handler in handlers:
                if (owner.id, handler) not in seen:
                    seen.add((owner.id, handler))
                    yield _edge(owner.id, handler, line, arguments, f"{method} {asked}", len(handlers))

    def _path(self, said: Said) -> str | None:
        """The path a request names, with ANY for each part the test computes; None when it is no path of this
        app (another host, or nothing readable before the first segment)."""
        text = self._template(said, PATH_DEPTH)
        if text is not None and text.startswith(("http://", "https://")):
            url = urlsplit(text)
            text = (url.path or "/") if url.hostname in _TEST_HOSTS else None
        if text is None or not text.startswith("/"):
            return None
        parts = path_parts(text)
        return text if not parts or any(ANY not in p for p in parts) else None

    def _template(self, said: Said, depth: int) -> str | None:
        if said is None or depth < 0:
            return None
        known = self.idx.const_str(self.fp, said)
        if known is not None:
            return known
        if said[0] == "format":  # an f-string with a part the test computes
            return "".join(part if isinstance(part, str) else self.idx.const_str(self.fp, part) or ANY for part in said[1])
        if said[0] == "+":  # ``"/orders/" + str(order_id)``
            return "".join(self._template(side, depth - 1) or ANY for side in said[1:])
        return self._template(said[2], depth - 1) if said[0] == "name" and len(said) > 2 else None

    def _handlers(self, method: str, path: str | None, name: str | None) -> list[str]:
        """The handlers the best-fitting routes name (see the module doc)."""
        found = self.table.best(method, path_parts(path)) if path is not None else _by_name(self.table.routes, method, name or "")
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


def _edge(test: str, handler: str, line: int, arguments: int, request: str, candidates: int) -> Edge:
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
            "arg_count": arguments,
            "request": request,
        },
    )
