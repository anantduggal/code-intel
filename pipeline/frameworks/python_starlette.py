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
from collections.abc import Iterable
from functools import cached_property
from typing import Any

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.frameworks import routes
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit, Ways
from pipeline.frameworks.context import FrameworkCtx, local_name
from pipeline.frameworks.pyindex import PyIndex, py_index
from pipeline.frameworks.pynotes import Said

_HTTP = ("get", "post", "put", "patch", "delete", "head", "options")
_MAX_DEPTH = 6


class StarlettePlugin(BaseFrameworkPlugin):
    id = "starlette"
    display_name = "Starlette"
    packages = frozenset({"starlette", "fastapi"})

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        """The Endpoints that each ``Route(...)`` call declares: one per Mount path it is under and method it serves."""
        idx = py_index(ctx)
        mounts = _Mounts(ctx, idx, self.packages)
        for fp in ctx.files("python"):
            found = idx.web(fp, self.id).get("routes", ())
            for kind, said, endpoint, methods, around, line in found if found and idx.imports_any(fp, self.packages) else ():
                raw = idx.const_str(fp, said)
                if raw is None:
                    continue
                served = _served(ctx, idx.resolve(fp, endpoint) if endpoint else None, kind, methods)
                for (prefix, dynamic), tests in mounts.served(fp, around).items():
                    full = routes.join(prefix, raw)
                    for method, handler in served:
                        yield EndpointHit(
                            method=method,
                            path=routes.canonical(full, "brace"),
                            handler_id=handler.id if handler is not None else None,
                            file_path=fp,
                            line=line,
                            framework=self.id,
                            metadata={"raw_path": full, **({"prefix_dynamic": True} if dynamic else {})},
                            tests=tests,
                        )


def _served(ctx: FrameworkCtx, target: Node | None, kind: str, methods: list[str] | None) -> list[tuple[str, Node | None]]:
    """(METHOD, handler) for each method a route serves; the handler None when the endpoint cannot be resolved."""
    if kind == "ws":
        return [("WS", target)]
    if target is not None and target.kind == NodeKind.CLASS:
        found = [(verb.upper(), ctx.symbol(target.file_path, f"{local_name(target)}.{verb}")) for verb in _HTTP]
        return [(m, h) for m, h in found if h is not None]
    return [(m.upper(), target) for m in methods or ["GET"]]


class _Mounts:
    """The paths a route object is served under: the ``Mount`` calls around it and, for a list held in a
    module-level name, the Mounts that name it. ``around``: where the object stands (``pynotes._around``)."""

    def __init__(self, ctx: FrameworkCtx, idx: PyIndex, packages: frozenset[str]) -> None:
        self.ctx, self.idx, self.packages = ctx, idx, packages

    def served(self, fp: str, around: list[Any]) -> dict[tuple[str, bool], tuple[str, ...]]:
        """(prefix, dynamic) for each way an object is served, with the files of the tests that alone serve it there."""
        ways: Ways[tuple[str, bool]] = Ways()
        for prefix, dynamic, test in self._prefixes(fp, around, 0):
            ways.add((prefix, dynamic), test)
        return ways.places()

    def _prefixes(self, fp: str, around: list[Any], depth: int) -> list[tuple[str, bool, str]]:
        paths, name = around
        known = [self.idx.const_str(fp, path) for path in reversed(paths)]
        own, dynamic = [path or "" for path in known], None in known
        outer = self._named(fp, name, depth) if name is not None else []
        return [(routes.join(p, *own), d or dynamic, t) for p, d, t in outer] or [
            (routes.join(*own), dynamic, self.ctx.loaded_by_tests(fp))
        ]

    def _named(self, fp: str, name: str, depth: int) -> list[tuple[str, bool, str]]:
        """The paths of the Mounts whose ``routes=`` names the module-level list *name* of *fp*."""
        if depth >= _MAX_DEPTH:
            return []
        out = []
        for mfp, said, around in self._naming.get((fp, name), ()):
            path = self.idx.const_str(mfp, said)
            for prefix, dynamic, test in self._prefixes(mfp, around, depth + 1):
                out.append((routes.join(prefix, path or ""), dynamic or path is None, test or self.ctx.loaded_by_tests(mfp)))
        return out

    @cached_property
    def _naming(self) -> dict[tuple[str, str], list[tuple[str, Said, list[Any]]]]:
        """(file, list name) -> the Mount calls whose ``routes=`` names it: file, path, where it stands."""
        out = defaultdict(list)
        for fp in self.ctx.files("python"):
            found = self.idx.web(fp, StarlettePlugin.id).get("mounts", ())
            for listed, said, around in found if found and self.idx.imports_any(fp, self.packages) else ():
                target = self.idx.resolve_module_attr(fp, listed)
                if target is not None:
                    out[target].append((fp, said, around))
        return out
