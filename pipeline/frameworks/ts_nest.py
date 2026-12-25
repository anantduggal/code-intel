"""NestJS: ``@Controller("cats")`` classes whose ``@Get(":id")`` methods are routes, and the classes and methods
Nest's container and event loop call.

Routes: global prefix + version + module path + controller path + method path, in the order of Nest's own
``RoutePathFactory`` (packages/core/router/route-path-factory.ts); each may be omitted, a string (a literal, a constant or a
string enum member such as ``RouteKey.Asset``), or (controller) ``{ path }`` / an array, which gives one route per
path. ``@Sse(path)`` serves GET. A controller path that is there but cannot be read gives its routes with
``prefix_dynamic`` set and only the method path; a method path that cannot be read gives no route. The global prefix,
the version and the module path are those of each app that serves the controller (``ts_nest_apps``): one that two apps
import has a route in each. Where one of them cannot be read, the front of the path is open.

Alive roots (from decorators, which TypeScript symbols do not carry as metadata, so they are read from the tree):
classes decorated as Nest providers / controllers / modules / resolvers / gateways / filters, their methods that a
Nest decorator marks (routes, schedules, events, message patterns, GraphQL fields), and the lifecycle and interface
methods Nest calls on them (``onModuleInit``, ``canActivate``, ``intercept``, ``transform``, ``catch``, ...).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import product
from typing import Any, NamedTuple

from pipeline.frameworks import routes, tsast
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.ts_nest_apps import NestApps, Versions, versions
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


class _Method(NamedTuple):
    name: str
    verb: str
    paths: list[str]
    versions: Versions
    line: int


@dataclass
class _Controller:
    file: str
    name: str
    paths: list[str]  # with ANY for what is computed when the code runs
    versions: Versions
    line: int
    methods: list[_Method] = field(default_factory=list)


class NestPlugin(BaseFrameworkPlugin):
    id = "nestjs"
    display_name = "NestJS"
    languages = frozenset({LANG})

    def applies(self, ctx: FrameworkCtx) -> bool:
        return bool(self._files(ctx))

    def _files(self, ctx: FrameworkCtx) -> list[str]:
        cached = ctx.__dict__.get("_nest_files")
        if cached is None:
            cached = [fp for fp in ctx.files(LANG) if (src := ctx.source(fp)) is not None and b"@nestjs/" in src]
            ctx.__dict__["_nest_files"] = cached
        return cached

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
            said = tsast.object_value(ctrl[0], "version") if ctrl and ctrl[0].type == "object" else None
            name, paths = tsast.txt(cls.child_by_field_name("name")), self._paths(idx, fp, ctrl[:1], "path")
            c = _Controller(fp, name, paths, versions(idx, fp, said), cls.start_point[0] + 1)
            body = cls.child_by_field_name("body")
            for m in body.named_children if body is not None else ():
                if m.type != "method_definition":
                    continue
                of_method = [tsast.decorator_call(d) for d in tsast.decorators(m)]
                version = next((args[0] for name, args in of_method if name == "Version" and args), None)
                for dname, dargs in of_method:
                    if dname in _ROUTE_DECORATORS:
                        c.methods.append(
                            _Method(
                                tsast.txt(m.child_by_field_name("name")),
                                _ROUTE_DECORATORS[dname],
                                self._paths(idx, fp, dargs[:1], None),
                                versions(idx, fp, version),
                                m.start_point[0] + 1,
                            )
                        )
            out.append(c)
        ctx.__dict__["_nest_controllers"] = out
        return out

    @staticmethod
    def _paths(idx, fp: str, args: list[Any], key: str | None) -> list[str]:
        """The paths a decorator argument names: none -> [""], a string, an array of strings, or ``{ path }``;
        with ANY for a part that is computed when the code runs."""
        if not args:
            return [""]
        arg = args[0]
        if arg.type == "object" and key is not None:
            arg = tsast.object_value(arg, key)
            if arg is None:
                return [""]
        return idx.texts(fp, arg) or [""]

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        if not self._files(ctx):
            return
        apps = NestApps(ctx, self._classes(ctx))
        for c in self._controllers(ctx):
            fronts = apps.fronts((c.file, c.name))
            tests = tuple(filter(None, [ctx.test(c.file)]))  # a test's own controller
            for method in c.methods:
                handler = ctx.symbol(c.file, f"{c.name}.{method.name}")
                served = [
                    routes.join(front.prefix.before(method.verb, routes.join(*own) or "/"), version, *own)
                    for front in fronts
                    for version in front.versioning.parts(method.versions or c.versions)
                    for own in product([front.module], c.paths, method.paths)
                    if not routes.is_unread(own[-1])
                ]
                for full, is_open in dict.fromkeys(map(routes.known_end, served)):
                    full = full or "/"
                    meta: dict[str, object] = {"controller": c.name, "raw_path": full}
                    if is_open:  # @Controller(somethingComputed): only the end is known
                        meta["prefix_dynamic"] = True
                    for path in dict.fromkeys(
                        routes.canonical(form, "colon") for form in routes.colon_forms(full)
                    ):  # with an optional part, and without
                        yield EndpointHit(
                            method.verb, path, handler.id if handler else None, c.file, method.line, self.id, meta, tests=tests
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
