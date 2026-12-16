"""NestJS: ``@Controller("cats")`` classes whose ``@Get(":id")`` methods are routes, and the classes and methods
Nest's container and event loop call.

Routes: global prefix + controller path + method path; each may be omitted, a string (a literal, a constant or a
string enum member such as ``RouteKey.Asset``), or (controller) ``{ path }`` / an array, which gives one route per
path. ``@Sse(path)`` serves GET. A controller path that is there but cannot be read gives its routes with
``prefix_dynamic`` set and only the method path; a method path that cannot be read gives no route. The global prefix
(``app.setGlobalPrefix("api", { exclude })``) applies to the app that sets it: the controllers under the same nearest
``package.json`` (a repo of several Nest apps, such as Nest's own samples, sets it for one of them), except the
routes its ``exclude`` list names (a path, or ``{ path, method }``; exact paths, not patterns). An app that sets two
different prefixes gets none. ``RouterModule`` trees and versioning are not read yet.

Alive roots (from decorators, which TypeScript symbols do not carry as metadata, so they are read from the tree):
classes decorated as Nest providers / controllers / modules / resolvers / gateways / filters, their methods that a
Nest decorator marks (routes, schedules, events, message patterns, GraphQL fields), and the lifecycle and interface
methods Nest calls on them (``onModuleInit``, ``canActivate``, ``intercept``, ``transform``, ``catch``, ...).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any

from pipeline.frameworks import routes, tsast
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.tsindex import LANG, ts_index

_ROUTE_DECORATORS = {
    "Get": "GET",
    "Post": "POST",
    "Put": "PUT",
    "Patch": "PATCH",
    "Delete": "DELETE",
    "Options": "OPTIONS",
    "Head": "HEAD",
    "All": "ANY",
    "Search": "SEARCH",
    "Sse": "GET",
}
_CLASS_DECORATORS = {
    "Controller",
    "Injectable",
    "Module",
    "Resolver",
    "WebSocketGateway",
    "Catch",
    "Processor",
    "Global",
    "Scene",
    "Update",
    "Command",
    "SubCommand",
    "QueryHandler",
    "CommandHandler",
    "EventsHandler",
    "Saga",
}
_METHOD_DECORATORS = set(_ROUTE_DECORATORS) | {
    "Cron",
    "Interval",
    "Timeout",
    "OnEvent",
    "MessagePattern",
    "EventPattern",
    "SubscribeMessage",
    "Query",
    "Mutation",
    "Subscription",
    "ResolveField",
    "ResolveReference",
    "Process",
    "OnQueueActive",
    "OnQueueCompleted",
    "OnQueueFailed",
    "OnWorkerEvent",
    "Sse",
    "GrpcMethod",
    "GrpcStreamMethod",
    "Option",
    "Action",
    "On",
    "Start",
    "Help",
}
# What Nest calls on the classes it manages (lifecycle hooks and the guard / interceptor / pipe / filter /
# middleware / module / strategy interfaces)
_LIFECYCLE = {
    "onModuleInit",
    "onApplicationBootstrap",
    "onModuleDestroy",
    "beforeApplicationShutdown",
    "onApplicationShutdown",
    "canActivate",
    "intercept",
    "transform",
    "catch",
    "use",
    "configure",
    "validate",
    "handleConnection",
    "handleDisconnect",
    "afterInit",
    "execute",
    "handle",
    "run",
    "createTypeOrmOptions",
    "createMongooseOptions",
    "createJwtOptions",
    "createGqlOptions",
}


@dataclass
class _Controller:
    file: str
    name: str
    paths: list[str | None]  # None: a path that is there but cannot be read
    line: int
    methods: list[tuple[str, str, list[str | None], int]] = field(default_factory=list)  # (name, verb, paths, line)


class NestPlugin(BaseFrameworkPlugin):
    id = "nestjs"
    display_name = "NestJS"
    languages = frozenset({LANG})

    def applies(self, ctx: FrameworkCtx) -> bool:
        return bool(self._files(ctx))

    def _files(self, ctx: FrameworkCtx) -> list[str]:
        cached = ctx.__dict__.get("_nest_files")
        if cached is None:
            cached = [fp for fp in ctx.files(LANG, scan_only=False) if (src := ctx.source(fp)) is not None and b"@nestjs/" in src]
            ctx.__dict__["_nest_files"] = cached
        return cached

    def _global_prefixes(self, ctx: FrameworkCtx) -> dict[str, tuple[str, set[tuple[str | None, str]]]]:
        """App directory (the nearest package.json's) -> (the global prefix its bootstrap sets, the routes excluded
        from it as (method or None for any, match key))."""
        idx = ts_index(ctx)
        found: dict[str, set[str]] = {}
        excluded: dict[str, set[tuple[str | None, str]]] = {}
        for fp in self._files(ctx):
            src = ctx.source(fp)
            if src is None or b"setGlobalPrefix" not in src:
                continue
            for node in idx.find(fp, {"call_expression"}):
                call = tsast.as_call(node)
                if call is not None and call.method == "setGlobalPrefix" and call.args:
                    s = idx.string(fp, call.args[0])
                    if s is not None:
                        app = ctx.ts_package_dir(fp)
                        found.setdefault(app, set()).add(s)
                        opts = call.args[1] if len(call.args) > 1 else None
                        exclude = tsast.object_value(opts, "exclude") if opts is not None and opts.type == "object" else None
                        excluded.setdefault(app, set()).update(self._excluded(idx, fp, exclude))
        return {d: (next(iter(v)), excluded.get(d, set())) for d, v in found.items() if len(v) == 1}

    @staticmethod
    def _excluded(idx, fp: str, node: Any) -> Iterable[tuple[str | None, str]]:
        """(method or None, match key) per entry of a ``setGlobalPrefix`` ``exclude`` list: ``"health"`` or
        ``{ path: "health", method: RequestMethod.GET }``; the list may be a constant, here or imported."""
        found = idx.value(fp, node) if node is not None else None
        if found is None or found[1].type != "array":
            return
        vfp, arr = found
        for el in arr.named_children:
            if el.type == "spread_element":  # [...excludePaths, "health"]
                yield from NestPlugin._excluded(idx, vfp, el.named_children[0] if el.named_children else None)
                continue
            item = idx.value(vfp, el)
            if item is None:
                continue
            ifp, item_node = item
            method = None
            if item_node.type == "object":
                m = tsast.object_value(item_node, "method")
                method = tsast.txt(m).rsplit(".", 1)[-1].upper() if m is not None else None
                item_node = tsast.object_value(item_node, "path")
            path = idx.string(ifp, item_node) if item_node is not None else None
            if path is not None:
                yield (None if method in (None, "ALL") else method, routes.match_key(routes.canonical(path, "colon")))

    def _classes(self, ctx: FrameworkCtx) -> list[tuple[str, Any, list[tuple[str, list[Any]]]]]:
        """(file, class node, [(decorator name, args)]) for every class in a file that imports NestJS; read once
        for routes and alive roots."""
        cached = ctx.__dict__.get("_nest_classes")
        if cached is None:
            idx = ts_index(ctx)
            cached = ctx.__dict__["_nest_classes"] = [
                (fp, cls, [tsast.decorator_call(d) for d in tsast.decorators(cls)])
                for fp in self._files(ctx)
                for cls in idx.find(fp, {"class_declaration", "abstract_class_declaration"})
            ]
        return cached

    def _controllers(self, ctx: FrameworkCtx) -> list[_Controller]:
        cached = ctx.__dict__.get("_nest_controllers")
        if cached is not None:
            return cached
        idx = ts_index(ctx)
        out = []
        for fp, cls, decs in self._classes(ctx):
            ctrl = next((args for name, args in decs if name == "Controller"), None)
            if ctrl is None:
                continue
            c = _Controller(fp, tsast.txt(cls.child_by_field_name("name")), self._paths(idx, fp, ctrl[:1], "path"), cls.start_point[0] + 1)
            body = cls.child_by_field_name("body")
            for m in body.named_children if body is not None else ():
                if m.type != "method_definition":
                    continue
                for dname, dargs in (tsast.decorator_call(d) for d in tsast.decorators(m)):
                    if dname in _ROUTE_DECORATORS:
                        c.methods.append(
                            (
                                tsast.txt(m.child_by_field_name("name")),
                                _ROUTE_DECORATORS[dname],
                                self._paths(idx, fp, dargs[:1], None),
                                m.start_point[0] + 1,
                            )
                        )
            out.append(c)
        ctx.__dict__["_nest_controllers"] = out
        return out

    @staticmethod
    def _paths(idx, fp: str, args: list[Any], key: str | None) -> list[str | None]:
        """The paths a decorator argument names: none -> [""], a string, an array of strings, or ``{ path }``;
        None for a path that is there but cannot be read."""
        if not args:
            return [""]
        arg = args[0]
        if arg.type == "object" and key is not None:
            arg = tsast.object_value(arg, key)
            if arg is None:
                return [""]
        found = idx.value(fp, arg)
        if found is not None and found[1].type == "array":
            return [idx.string(found[0], a) for a in found[1].named_children] or [""]
        return [idx.string(fp, arg)]

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        if not self._files(ctx):
            return
        prefixes = self._global_prefixes(ctx)
        for c in self._controllers(ctx):
            if ctx.scan_files is not None and c.file not in ctx.scan_files:
                continue
            gprefix, excluded = prefixes.get(ctx.ts_package_dir(c.file), ("", set())) if prefixes else ("", set())
            for mname, verb, mpaths, line in c.methods:
                handler = ctx.symbol(c.file, f"{c.name}.{mname}")
                for cpath in c.paths:
                    for mpath in mpaths:
                        if mpath is None:
                            continue
                        meta: dict[str, object] = {"controller": c.name}
                        if cpath is None:  # @Controller(somethingComputed): only the method's own path is known
                            full = routes.join(mpath)
                            meta["prefix_dynamic"] = True
                        else:
                            own = routes.join(cpath, mpath)
                            key = routes.match_key(routes.canonical(own, "colon"))
                            out = (None, key) in excluded or (verb, key) in excluded
                            full = own if out else routes.join(gprefix, cpath, mpath)
                        meta["raw_path"] = full
                        yield EndpointHit(
                            verb, routes.canonical(full, "colon"), handler.id if handler else None, c.file, line, self.id, meta
                        )

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots: dict[str, str] = {}
        for fp, cls, decs in self._classes(ctx):
            cname = tsast.txt(cls.child_by_field_name("name"))
            nest = [n for n, _ in decs if n in _CLASS_DECORATORS]
            if nest:
                node = ctx.symbol(fp, cname)
                if node is not None:
                    roots.setdefault(node.id, f"alive_framework: {self.id}: @{nest[0]} class")
            body = cls.child_by_field_name("body")
            for m in body.named_children if body is not None else ():
                if m.type != "method_definition":
                    continue
                mname = tsast.txt(m.child_by_field_name("name"))
                mdecs = [n for n, _ in (tsast.decorator_call(d) for d in tsast.decorators(m)) if n in _METHOD_DECORATORS]
                reason = (
                    f"@{mdecs[0]} method"
                    if mdecs
                    else f"{mname}() Nest calls on @{nest[0]} classes"
                    if nest and mname in _LIFECYCLE
                    else f"Nest's injector constructs @{nest[0]} classes"
                    if nest and mname == "constructor"
                    else None
                )
                node = ctx.symbol(fp, f"{cname}.{mname}") if reason else None
                if node is not None:
                    roots.setdefault(node.id, f"alive_framework: {self.id}: {reason}")
        return roots
