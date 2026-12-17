"""Starlette, and FastAPI's own route classes: routes declared as objects in a list.

``Route("/users/{id}", user, methods=["GET"])``, ``APIRoute(...)`` and ``WebSocketRoute("/ws", feed)`` become
Endpoints under the paths of the ``Mount("/api", routes=[...])`` calls around them. A list held in a module-level
name (``api = [Route(...)]``) is served under each ``Mount(..., routes=api)`` that names it, in its own file or one
that imports it, and at the root when no Mount names it. Methods come from ``methods=[...]``, else GET. An endpoint
that is a class (Starlette's ``HTTPEndpoint``) serves one route per HTTP method it defines, each handled by that
method. A route path that is not a readable string gives no route; a Mount path that is not gives the routes under
it ``prefix_dynamic``. Routes on a sub-application mounted with ``app.mount()`` are not read.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from typing import Any

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.frameworks import pyast, routes
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit
from pipeline.frameworks.context import FrameworkCtx, local_name
from pipeline.frameworks.pyindex import PyIndex, py_index

_ROUTE_KINDS = {"Route": "http", "APIRoute": "http", "WebSocketRoute": "ws"}
_HTTP = ("get", "post", "put", "patch", "delete", "head", "options")
_MAX_DEPTH = 6


class StarlettePlugin(BaseFrameworkPlugin):
    id = "starlette"
    display_name = "Starlette"
    packages = frozenset({"starlette", "fastapi"})

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        idx = py_index(ctx)
        mounts = _Mounts(ctx, idx, self.packages)
        for fp in ctx.files("python"):
            src = ctx.source(fp)
            if not src or b"Route(" not in src or not idx.imports_any(fp, self.packages) or idx.tree(fp) is None:
                continue
            for node in pyast.walk(idx.tree(fp), frozenset({"call"})):
                yield from self._hits(ctx, idx, mounts, fp, node)

    def _hits(self, ctx: FrameworkCtx, idx: PyIndex, mounts: _Mounts, fp: str, node: Any) -> Iterator[EndpointHit]:
        """The Endpoints one ``Route(...)`` call declares: one per Mount path it is under and method it serves."""
        found = _route_call(idx, fp, node)
        if found is None:
            return
        call, kind, raw = found
        served = _served(ctx, idx, fp, call, kind)
        for prefix, dynamic in mounts.prefixes(fp, node):
            full = routes.join(prefix, raw)
            for method, handler in served:
                yield EndpointHit(
                    method=method,
                    path=routes.canonical(full, "brace"),
                    handler_id=handler.id if handler is not None else None,
                    file_path=fp,
                    line=node.start_point[0] + 1,
                    framework=self.id,
                    metadata={"raw_path": full, **({"prefix_dynamic": True} if dynamic else {})},
                )


def _route_call(idx: PyIndex, fp: str, node: Any) -> tuple[pyast.Call, str, str] | None:
    """(call, "http" or "ws", path) for a route object with a readable path; None for any other call."""
    call = pyast.as_call(node)
    kind = _ROUTE_KINDS.get((call.func or "").rsplit(".", 1)[-1]) if call is not None else None
    raw = idx.const_str(fp, call.arg(0, "path")) if call is not None and kind is not None else None
    return (call, kind, raw) if call is not None and kind is not None and raw is not None else None


def _served(ctx: FrameworkCtx, idx: PyIndex, fp: str, call: pyast.Call, kind: str) -> list[tuple[str, Node | None]]:
    """(METHOD, handler) for each method a route serves; the handler None when the endpoint cannot be resolved."""
    ref = pyast.dotted(call.arg(1, "endpoint"))
    target = idx.resolve(fp, ref) if ref else None
    if kind == "ws":
        return [("WS", target)]
    if target is not None and target.kind == NodeKind.CLASS:
        found = [(verb.upper(), ctx.symbol(target.file_path, f"{local_name(target)}.{verb}")) for verb in _HTTP]
        return [(m, h) for m, h in found if h is not None]
    methods = pyast.string_list(call.kwargs.get("methods")) or ["GET"]
    return [(m.upper(), target) for m in methods]


class _Mounts:
    """The paths a route object is served under: the ``Mount`` calls around it and, for a list held in a
    module-level name, the Mounts that name it."""

    def __init__(self, ctx: FrameworkCtx, idx: PyIndex, packages: frozenset[str]) -> None:
        self.ctx, self.idx, self.packages = ctx, idx, packages
        self._naming: dict[tuple[str, str], list[tuple[str, Any]]] | None = None

    def prefixes(self, fp: str, node: Any, depth: int = 0) -> list[tuple[str, bool]]:
        """(prefix, dynamic) for each way the object at *node* is served."""
        own: list[str] = []
        dynamic, name = False, None
        for cur in _ancestors(node):
            mount = self._mount_path(fp, cur)
            if mount is not None:
                own.insert(0, mount[0])
                dynamic = dynamic or mount[1]
            name = _module_name(cur)
            if name is not None:
                break
        outer = self._named(fp, name, depth) if name is not None else []
        return [(routes.join(p, *own), d or dynamic) for p, d in outer] or [(routes.join(*own), dynamic)]

    def _mount_path(self, fp: str, node: Any) -> tuple[str, bool] | None:
        """(path, dynamic) of a ``Mount(...)`` call; None for any other node."""
        call = pyast.as_call(node) if _is_mount(node) else None
        if call is None:
            return None
        path = self.idx.const_str(fp, call.arg(0, "path"))
        return (path or "", path is None)

    def _named(self, fp: str, name: str, depth: int) -> list[tuple[str, bool]]:
        """The paths of the Mounts whose ``routes=`` names the module-level list *name* of *fp*."""
        if depth >= _MAX_DEPTH:
            return []
        out = []
        for mfp, mount_node in self._mounts_naming().get((fp, name), []):
            path, unread = self._mount_path(mfp, mount_node) or ("", False)
            for prefix, dynamic in self.prefixes(mfp, mount_node, depth + 1):
                out.append((routes.join(prefix, path), dynamic or unread))
        return out

    def _mounts_naming(self) -> dict[tuple[str, str], list[tuple[str, Any]]]:
        """(file, list name) -> the Mount calls whose ``routes=`` names it, read once."""
        if self._naming is None:
            self._naming = defaultdict(list)
            for fp in self.ctx.files("python", scan_only=False):
                src = self.ctx.source(fp)
                if src and b"Mount(" in src and self.idx.imports_any(fp, self.packages) and self.idx.tree(fp) is not None:
                    for node in pyast.walk(self.idx.tree(fp), frozenset({"call"})):
                        target = self._listed(fp, node)
                        if target is not None:
                            self._naming[target].append((fp, node))
        return self._naming

    def _listed(self, fp: str, node: Any) -> tuple[str, str] | None:
        """(file, name) of the module-level list a ``Mount(..., routes=name)`` call names."""
        call = pyast.as_call(node) if _is_mount(node) else None
        ref = pyast.dotted(call.arg(2, "routes")) if call is not None else None
        return self.idx.resolve_module_attr(fp, ref) if ref else None


def _ancestors(node: Any) -> Iterator[Any]:
    cur = node.parent
    while cur is not None:
        yield cur
        cur = cur.parent


def _is_mount(node: Any) -> bool:
    call = pyast.as_call(node) if node.type == "call" else None
    return call is not None and (call.func or "").rsplit(".", 1)[-1] == "Mount"


def _module_name(node: Any) -> str | None:
    """The name a module-level ``name = [...]`` assigns, for its assignment node; else None."""
    left = node.child_by_field_name("left") if node.type == "assignment" else None
    stmt = node.parent
    module = stmt.parent if stmt is not None and stmt.type == "expression_statement" else None
    if left is None or left.type != "identifier" or module is None or module.type != "module":
        return None
    return pyast.txt(left)
