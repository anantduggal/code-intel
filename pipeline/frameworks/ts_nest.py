"""NestJS: ``@Controller("cats")`` classes whose ``@Get(":id")`` methods are routes, and the classes and methods
Nest's container and event loop call.

Routes: global prefix + version + module path + controller path + method path, in the order of Nest's own
``RoutePathFactory`` (packages/core/router/route-path-factory.ts); each may be omitted, a string (a literal, a constant or a
string enum member such as ``RouteKey.Asset``), or (controller) ``{ path }`` / an array, which gives one route per
path. ``@Sse(path)`` serves GET. A controller path that is there but cannot be read gives its routes with
``prefix_dynamic`` set and only the method path; a method path that cannot be read gives no route. The global prefix
(``app.setGlobalPrefix("api", { exclude })``) applies to the app that sets it: the controllers under the same nearest
``package.json`` (a repo of several Nest apps, such as Nest's own samples, sets it for one of them), except the
routes its ``exclude`` list names (a path, or ``{ path, method }``; exact paths, not patterns; asked without the
version). An app that sets two different prefixes gets none.

The version (``app.enableVersioning()``) stands in the address where its type is URI: that of ``@Version``, else of the
controller, else ``defaultVersion``, one route for each. The module path is that of ``RouterModule.register([...])``, for
the controllers that the module lists. Where either cannot be read, the front of the path is open.

Alive roots (from decorators, which TypeScript symbols do not carry as metadata, so they are read from the tree):
classes decorated as Nest providers / controllers / modules / resolvers / gateways / filters, their methods that a
Nest decorator marks (routes, schedules, events, message patterns, GraphQL fields), and the lifecycle and interface
methods Nest calls on them (``onModuleInit``, ``canActivate``, ``intercept``, ``transform``, ``catch``, ...).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any, NamedTuple

from pipeline.frameworks import routes, tsast
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.route_match import ANY
from pipeline.frameworks.tsindex import LANG, TsIndex, ts_index
from pipeline.ts_parser import unwrap_expression
from pipeline.ts_texts import NAMES, may_have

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


_MAX_STEPS = 8  # constants followed from one to the next
_NEUTRAL = ""  # the version of a route that has none in its address: ``VERSION_NEUTRAL``

Versions = list[str] | None  # with ANY for one that is computed when the code runs; None where none is said
ClassAt = tuple[str, str]  # (file, name)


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


@dataclass(frozen=True)
class _Versioning:
    """What ``app.enableVersioning()`` says of the addresses: https://docs.nestjs.com/techniques/versioning."""

    in_path: bool | None = True  # None where that cannot be read
    prefix: str = "v"
    default: tuple[str, ...] = ()

    def parts(self, said: Versions) -> list[str]:
        """What stands in the address for the versions that a route has."""
        versions = said or [*self.default]
        if self.in_path is False or not versions:
            return [""]
        return [version if version in (_NEUTRAL, ANY) else self.prefix + version if self.in_path else ANY for version in versions]


@dataclass
class _Modules:
    """The paths that ``RouterModule.register`` gives the modules of an app."""

    paths: dict[ClassAt, str] = field(default_factory=dict)
    is_open: bool = False  # a part of the tree cannot be read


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
                    app, prefix = ctx.ts_package_dir(fp), idx.text(fp, call.args[0])
                    if ANY in prefix and ctx.loaded_by_tests(fp):  # the app that a test makes says nothing of the project's own
                        continue
                    found.setdefault(app, set()).add(prefix)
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

    def _of_apps(self, ctx: FrameworkCtx, word: bytes) -> Iterator[tuple[tuple[str, bool], str, tsast.Call]]:
        """(app, file, call) of each call in a file with a word. An app is the nearest package.json's directory, and whether a test makes it: that
        says nothing of the application, nor the application of it."""
        for fp in self._files(ctx):
            if word in (ctx.source(fp) or b""):
                for node in ts_index(ctx).find(fp, {"call_expression"}):
                    call = tsast.as_call(node)
                    if call is not None:
                        yield (ctx.ts_package_dir(fp), bool(ctx.loaded_by_tests(fp))), fp, call

    def _versionings(self, ctx: FrameworkCtx) -> dict[tuple[str, bool], _Versioning]:
        """App -> how it puts versions into its addresses."""
        idx, found = ts_index(ctx), defaultdict[tuple[str, bool], set[_Versioning]](set)
        for app, fp, call in self._of_apps(ctx, b"enableVersioning"):
            if call.method != "enableVersioning":
                continue
            held = idx.value(fp, call.args[0]) if call.args else None
            if call.args and (held is None or held[1].type != "object"):
                found[app].add(_Versioning(None))
            elif held is None:
                found[app].add(_Versioning())
            else:
                at, options = held
                kind, prefix = _last(idx, at, tsast.object_value(options, "type")), tsast.object_value(options, "prefix")
                in_path = _member_of(idx, kind, "VersioningType") or (None if kind[1] is not None or may_have(options, "type") else "none")
                text = "v" if prefix is None else "" if tsast.txt(prefix) == "false" else idx.text(at, prefix)
                default = self._versions(idx, at, tsast.object_value(options, "defaultVersion")) or ()
                found[app].add(_Versioning(in_path == "URI" if in_path is not None else None, text, tuple(default)))
        return {app: next(iter(each)) if len(each) == 1 else _Versioning(None) for app, each in found.items()}

    @staticmethod
    def _versions(idx: TsIndex, fp: str, node: Any) -> Versions:
        """``"1"``, ``["1", "2"]``, ``VERSION_NEUTRAL``."""
        if node is None:
            return None
        held = idx.value(fp, node)
        each = [(held[0], c) for c in held[1].named_children if c.type != "comment"] if held and held[1].type == "array" else [(fp, node)]
        return [_NEUTRAL if _is_nests(idx, _last(idx, at, one), "VERSION_NEUTRAL") else idx.text(at, one) for at, one in each]

    def _modules(self, ctx: FrameworkCtx) -> dict[tuple[str, bool], _Modules]:
        """App -> the paths of its modules."""
        idx, found = ts_index(ctx), dict[tuple[str, bool], _Modules]()
        for app, fp, call in self._of_apps(ctx, b"RouterModule"):
            if call.method != "register" or not call.args or not _is_nests(idx, (fp, call.receiver), "RouterModule"):
                continue
            modules, own = found.setdefault(app, _Modules()), dict[ClassAt, str]()
            for module, path in self._tree(idx, fp, call.args[0], None):
                if module is None:
                    modules.is_open = True
                else:
                    own[module] = path  # of one that stands there twice the last path counts
            for module, path in own.items():  # which of two trees comes last nobody can say
                modules.paths[module] = path if modules.paths.get(module, path) == path else ANY
        return found

    def _tree(self, idx: TsIndex, fp: str, node: Any, parent: str | None) -> Iterator[tuple[ClassAt | None, str]]:
        """(module, path) in the order of Nest's ``flattenRoutePaths``: the children that are a class have the path of their parent, then each
        module, and at once what is below it. (None, "") for what cannot be read."""
        each = [*self._elements(idx, fp, node)]
        for held in each:
            module = _class_at(idx, *held) if held is not None and held[1].type != "object" else None
            if held is None or (held[1].type != "object" and (parent is not None or module is None)):
                yield module, parent or ""
        for file, item in (held for held in each if held is not None and held[1].type == "object"):
            path, module, children = (tsast.object_value(item, key) for key in ("path", "module", "children"))
            full = routes.join(parent or "", idx.text(file, path)) if path is not None else parent or ""
            if module is not None and path is not None:
                yield _class_at(idx, file, module), full
            if children is not None:
                yield from self._tree(idx, file, children, full)

    def _elements(self, idx: TsIndex, fp: str, node: Any) -> Iterator[tuple[str, Any] | None]:
        """(file, expression) of each one of a list, also of those that it spreads; None for a list that cannot be read."""
        held = idx.value(fp, node) if node is not None else None
        if held is None or held[1].type != "array":
            yield None
            return
        for one in held[1].named_children:
            if one.type == "spread_element":
                yield from self._elements(idx, held[0], one.named_children[0])
            elif one.type != "comment":
                yield _last(idx, held[0], one)

    def _module_paths(self, ctx: FrameworkCtx) -> tuple[dict[tuple[bool, ClassAt], list[str]], set[tuple[str, bool]]]:
        """(whether a test makes the app, controller) -> the path of each module that lists it, whatever package the module stands in; and the apps
        where a controller that no list names may have any: ``UsersModule.forRoot()`` gives its own when the code runs."""
        idx, modules, out = ts_index(ctx), self._modules(ctx), defaultdict[tuple[bool, ClassAt], list[str]](list)
        given = defaultdict[tuple[bool, ClassAt], list[str]](list)
        for (_, in_a_test), of_app in modules.items():
            for module, path in of_app.paths.items():
                given[in_a_test, module] += [path] if path not in given[in_a_test, module] else []
        open_apps = {app for app, of_app in modules.items() if of_app.is_open or any(of_app.paths.values())}
        for fp, cls, decs in self._classes(ctx) if modules else ():
            args = next((args for name, args in decs if name == "Module"), None)
            if not args:
                continue
            app = (ctx.ts_package_dir(fp), bool(ctx.loaded_by_tests(fp)))
            own = given.get((app[1], (fp, tsast.txt(cls.child_by_field_name("name")))))
            paths = own or [ANY if app in modules and modules[app].is_open else ""]
            for held in self._controllers_of(idx, fp, args[0]):
                controller = _class_at(idx, *held) if held is not None else None
                if controller is not None:
                    out[app[1], controller] += [path for path in paths if path not in out[app[1], controller]]
                elif own:
                    open_apps.add(app)
        return out, open_apps

    def _controllers_of(self, idx: TsIndex, fp: str, options: Any) -> Iterator[tuple[str, Any] | None]:
        """What ``@Module(options)`` lists; None for what cannot be read."""
        held = idx.value(fp, options)
        if held is None or held[1].type != "object":
            yield None
        elif (listed := tsast.object_value(held[1], "controllers")) is not None:
            yield from self._elements(idx, held[0], listed)
        elif may_have(held[1], "controllers"):
            yield None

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
            c = _Controller(fp, name, paths, self._versions(idx, fp, said), cls.start_point[0] + 1)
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
                                self._versions(idx, fp, version),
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
        prefixes, versionings, (module_paths, open_apps) = self._global_prefixes(ctx), self._versionings(ctx), self._module_paths(ctx)
        for c in self._controllers(ctx):
            app = (ctx.ts_package_dir(c.file), bool(ctx.loaded_by_tests(c.file)))
            gprefix, excluded = prefixes.get(app[0], ("", set()))
            versioning = versionings.get(app, _Versioning(in_path=False))
            of_modules = module_paths.get((app[1], (c.file, c.name)), [ANY if app in open_apps else ""])
            tests = tuple(filter(None, [ctx.test(c.file)]))  # a test's own controller
            for method in c.methods:
                handler = ctx.symbol(c.file, f"{c.name}.{method.name}")
                served = [
                    (version, module, cpath, mpath)
                    for version in versioning.parts(method.versions or c.versions)
                    for module in of_modules
                    for cpath in c.paths
                    for mpath in method.paths
                    if not routes.is_unread(mpath)
                ]
                for version, *own in dict.fromkeys(served):
                    meta: dict[str, object] = {"controller": c.name}
                    key = routes.match_key(routes.canonical(routes.join(*own), "colon"))
                    out = (None, key) in excluded or (method.verb, key) in excluded
                    full, is_open = routes.known_end(routes.join("" if out else gprefix, version, *own))
                    full = full or "/"
                    if is_open:  # @Controller(somethingComputed): only the end is known
                        meta["prefix_dynamic"] = True
                    meta["raw_path"] = full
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


def _last(idx: TsIndex, fp: str, node: Any) -> tuple[str, Any]:
    """(file, expression) behind the constants that a name goes through, as far as they can be read."""
    found = (fp, unwrap_expression(node))
    for _ in range(_MAX_STEPS):
        more = idx.declared(*found) if found[1] is not None and found[1].type in (*NAMES, "member_expression") else None
        if more is None:
            break
        found = (more[0], unwrap_expression(more[1]))
    return found


def _is_nests(idx: TsIndex, held: tuple[str, Any], name: str) -> bool:
    """Whether a name is one that a file imports from Nest."""
    binding = idx.module(held[0]).bindings.get(tsast.txt(held[1])) if held[1] is not None and held[1].type in NAMES else None
    return binding is not None and binding.imported == name and binding.module.startswith("@nestjs/")


def _member_of(idx: TsIndex, held: tuple[str, Any], name: str) -> str | None:
    """``URI`` of ``VersioningType.URI``."""
    at, node = held
    if node is None or node.type != "member_expression" or not _is_nests(idx, (at, node.child_by_field_name("object")), name):
        return None
    return tsast.txt(node.child_by_field_name("property"))


def _class_at(idx: TsIndex, fp: str, node: Any) -> ClassAt | None:
    """The class that a name stands for: one of the file, or an imported one."""
    node = unwrap_expression(node)
    if node is None or node.type not in NAMES:
        return None
    name = tsast.txt(node)
    return idx.imported(fp, name) if name in idx.module(fp).bindings else (fp, name)
