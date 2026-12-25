"""Express and the routers shaped like it (Hono, koa-router, Fastify): ``app.get("/orders/:id", handler)``.

A *router object* is a variable made by a router factory (``express()``, ``express.Router()``, ``Router()``,
``new Hono()``, ``new Router()``, ``Fastify()``), a parameter typed as one (``(router: Router) => ...``), or a
parameter of an exported function that another file calls with a router (``require("./routes")(app)``). Routes are
``obj.<verb>(path, ...handlers)`` with at least a path and a handler (``app.get("env")`` reads a setting) and
``obj.route(path).<verb>(handler)`` chains. Mounts are ``obj.use(prefix?, child)`` (Express, koa-router's
``child.routes()``), ``obj.route(prefix, child)`` (Hono) and ``obj.register(plugin, { prefix })`` (Fastify),
across files through imports, ``require`` and exports. Prefixes compose from the objects nothing mounts, at most
``_MAX_PREFIXES`` per object; a ``Router()`` nothing visibly mounts keeps its own paths, marked
``prefix_dynamic``.

Alive roots: route handlers (through their Endpoints) and the middleware handed to ``use`` and to routes.
"""

from __future__ import annotations

from collections import defaultdict, deque
from collections.abc import Iterable, Set
from dataclasses import dataclass, field
from typing import Any, cast

from pipeline.frameworks import routes, tsast
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit, Ways
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.tsindex import LANG, ts_index

_PACKAGES = ("express", "hono", "koa-router", "@koa/router", "fastify")
_VERBS = {
    "get": "GET",
    "post": "POST",
    "put": "PUT",
    "patch": "PATCH",
    "delete": "DELETE",
    "del": "DELETE",
    "options": "OPTIONS",
    "head": "HEAD",
    "all": "ANY",
}
_TYPES = {"Router", "Express", "Application", "Hono", "FastifyInstance", "IRouter"}
#: What a plug-in of Fastify is declared as: its first parameter is the app. The first two are Fastify's own (types/plugin.d.ts), the others are made
#: from them by the type providers fastify-type-provider-zod, @fastify/type-provider-typebox and @fastify/type-provider-json-schema-to-ts.
_PLUGIN_TYPES = {
    *("FastifyPluginAsync", "FastifyPluginCallback", "FastifyPluginAsyncZod", "FastifyPluginCallbackZod"),
    *(
        "FastifyPluginAsyncTypebox",
        "FastifyPluginCallbackTypebox",
        "FastifyPluginAsyncJsonSchemaToTs",
        "FastifyPluginCallbackJsonSchemaToTs",
    ),
}
#: The methods of a Fastify app that give the same app back, by its published types: FastifyInstance in
#: https://github.com/fastify/fastify/blob/main/types/instance.d.ts, with register.d.ts and route.d.ts. ``route`` does so where it gets an
#: object: Express' ``app.route("/orders")`` is a route.
_GIVE_THE_APP_BACK = frozenset(
    {
        *("withTypeProvider", "register", "after", "ready", "route", "addSchema", "addHook", "addHttpMethod"),
        *("decorate", "decorateRequest", "decorateReply"),
        *("setNotFoundHandler", "setErrorHandler", "setGenReqId", "setChildLoggerFactory", "setReplySerializer", "setSchemaErrorFormatter"),
        *("setValidatorCompiler", "setSerializerCompiler", "setSchemaController"),
    }
)
#: What Fastify runs around a handler, one function or a list of them: https://fastify.dev/docs/latest/Reference/Routes/#options
_HOOKS = ("onRequest", "preParsing", "preValidation", "preHandler", "preSerialization", "onSend", "onResponse", "onError")
_MAX_PREFIXES = 8  # as for Django include(): bounded, so a mount cycle cannot multiply routes

Obj = tuple[str, str]  # (file, local name)
_FUNCTIONS = {"function_declaration", "function_expression", "function", "arrow_function", "generator_function_declaration"}


@dataclass
class _Route:
    method: str
    path: str
    handler: Any  # expression node
    middleware: list[Any]
    line: int
    of_file: str = (
        ""  # that the handler and the middleware stand in, where it is another one: ``app.route(route)`` with an imported ``route``
    )


@dataclass
class _FileScan:
    objects: set[str] = field(default_factory=set)
    same: dict[str, str] = field(default_factory=dict)  # another name of an object: ``const server = app.withTypeProvider<Zod>()``
    made: dict[int, str] = field(
        default_factory=dict
    )  # the expression that makes an object -> its name: ``Fastify().get("/orders", list)``
    behind: dict[int, Any] = field(default_factory=dict)  # a call -> what it gives back: a chain of routes is gone along once
    routes: dict[str, list[_Route]] = field(default_factory=lambda: defaultdict(list))
    mounts: list[tuple[str, str, Any, int]] = field(default_factory=list)  # (parent obj, prefix, child expr, line)
    installs: list[tuple[str, Any, int]] = field(default_factory=list)  # (obj passed, callee expr, arg index)
    middleware: list[Any] = field(default_factory=list)  # handler expressions passed to use()
    apps: set[str] = field(default_factory=set)  # objects made by express() / Fastify() / new Hono(): served at /
    path_texts: set[tuple[int, str, int]] = field(default_factory=set)  # the paths and prefixes with their line, and that of the call


class ExpressPlugin(BaseFrameworkPlugin):
    id = "express"
    display_name = "Express (and Hono, koa-router, Fastify)"
    languages = frozenset({LANG})

    def applies(self, ctx: FrameworkCtx) -> bool:
        return bool(self._scans(ctx))

    # -- per-file scan -------------------------------------------------------------------------------------

    def _scans(self, ctx: FrameworkCtx) -> dict[str, _FileScan]:
        cached = ctx.file_cache.scans.get(self.id)
        if cached is not None:
            return cast(dict[str, _FileScan], cached)
        idx = ts_index(ctx)
        out: dict[str, _FileScan] = {}
        for fp in self._files(ctx):
            if idx.tree(fp) is None:
                continue
            scan = self._scan(ctx, fp)
            if scan.objects:
                out[fp] = scan
        # Installer parameters: a function another file calls with one of its router objects
        # (require("./routes")(app)) routes on that object. Installers can nest, so a few rounds.
        for _ in range(3):
            grew = False
            for fp, scan in list(out.items()):
                for _obj, callee, argi in scan.installs:
                    target = self._function_param(ctx, fp, callee, argi)
                    if target is None:
                        continue
                    tfile, param = target
                    known = out[tfile].objects if tfile in out else set()
                    if param in known:
                        continue
                    if idx.tree(tfile) is not None:
                        out[tfile] = self._scan(ctx, tfile, extra_objects=known | {param})
                        grew = True
            if not grew:
                break
        ctx.file_cache.scans[self.id] = out
        return out

    def _scan(self, ctx: FrameworkCtx, fp: str, extra_objects: Set[str] = frozenset()) -> _FileScan:
        idx = ts_index(ctx)
        mod = idx.module(fp)
        scan = _FileScan()
        scan.objects |= set(extra_objects)
        for decl in idx.find(fp, {"variable_declarator"}):
            name, value = decl.child_by_field_name("name"), decl.child_by_field_name("value")
            if name is None or name.type != "identifier":
                continue
            while value is not None and value.type == "assignment_expression":  # var app = module.exports = express()
                value = value.child_by_field_name("right")
            made = _given_back(scan, value)
            kind = self._factory(ctx, fp, mod, made)
            if kind is not None:
                scan.objects.add(tsast.txt(name))
                scan.made[made.id] = tsast.txt(name)
                if kind == "app":
                    scan.apps.add(tsast.txt(name))
        for param in idx.find(fp, {"required_parameter", "optional_parameter"}):
            ann = param.child_by_field_name("type")
            ident = param.child_by_field_name("pattern")
            if ann is not None and ident is not None and ident.type == "identifier" and _type_name(ann) in _TYPES:
                scan.objects.add(tsast.txt(ident))
        again: dict[str, str] = {}  # a name -> that of what its value gives back
        others: set[str] = set()  # names of something else: ``const server = new Map()`` in another function
        for decl in idx.find(fp, {"variable_declarator"}):
            name, value = decl.child_by_field_name("name"), tsast.unwrap(decl.child_by_field_name("value"))
            if name is None or name.type != "identifier" or value is None:
                continue
            if value.type in _FUNCTIONS and _type_name(decl.child_by_field_name("type")) in _PLUGIN_TYPES:
                scan.objects.update(_parameter_names(value)[:1])
            elif value.type == "call_expression" and (one := _given_back(scan, value)) is not None and one.type == "identifier":
                again[tsast.txt(name)] = tsast.txt(one)
            else:
                others.add(tsast.txt(name))
        for name in again.keys() - others:
            one, seen = name, set[str]()
            while one in again and one not in seen:
                seen.add(one)
                one = again[one]
            if one in scan.objects and name not in scan.objects:
                scan.same[name] = one
        if not scan.objects:
            return scan
        for node in idx.find(fp, {"call_expression"}):
            call = tsast.as_call(node)
            if call is None:
                continue
            self._read_call(ctx, fp, scan, call)
        return scan

    @staticmethod
    def _files(ctx: FrameworkCtx) -> list[str]:
        """The files that ``_scan`` can find an object in: a factory comes from one of the packages, and the type of a parameter is known
        by its name, wherever that comes from. The parser has noted both, so no other file is parsed again. The words of a text decide
        nothing: the Apache licence says "either express or implied"."""
        return [
            fp
            for fp in ctx.files(LANG)
            if not (_TYPES | _PLUGIN_TYPES).isdisjoint(ctx.noted(fp).get("name_reads", ()))
            or any(ctx.ts_package_of(item["source"], fp) in _PACKAGES for item in ctx.noted(fp).get("imports", ()))
        ]

    @staticmethod
    def _factory(ctx: FrameworkCtx, fp: str, mod: tsast.ModuleInfo, value: Any) -> str | None:
        """ "app" for express() / Fastify() / new Hono(), "router" for express.Router() / Router() / new
        Router() (koa-router); None for anything else. The callee must come from one of the packages."""
        call = tsast.as_call(value)
        if call is None:
            return None
        callee = call.callee
        if callee.type == "member_expression":  # express.Router() / require("express").Router()
            obj, prop = callee.child_by_field_name("object"), tsast.txt(callee.child_by_field_name("property"))
            spec = tsast._require_of(obj)
            if spec is None and obj is not None and obj.type == "identifier":
                b = mod.bindings.get(tsast.txt(obj))
                spec = b.module if b is not None and b.imported in ("default", "*") else None
            pkg = ctx.ts_package_of(spec, fp) if spec is not None else None
            return "router" if pkg in _PACKAGES and prop == "Router" else None
        spec = tsast._require_of(callee)  # require("express")()
        if spec is not None:
            return "app" if ctx.ts_package_of(spec, fp) in _PACKAGES else None
        if callee.type != "identifier":
            return None
        b = mod.bindings.get(tsast.txt(callee))
        if b is None:
            return None
        pkg = ctx.ts_package_of(b.module, fp)
        if pkg not in _PACKAGES:
            return None
        if pkg in ("koa-router", "@koa/router") or b.imported == "Router":
            return "router"
        return "app" if b.imported in ("default", "*", "Hono", "Fastify", "fastify", "express") else None

    def _object_of(self, scan: _FileScan, expr: Any) -> str | None:
        """The object that an expression stands for: its name, another one of it, or a call that gives it back."""
        one = _given_back(scan, expr)
        if one is None or one.type != "identifier":
            return scan.made.get(one.id) if one is not None else None
        name = scan.same.get(tsast.txt(one), tsast.txt(one))
        return name if name in scan.objects else None

    @staticmethod
    def _path(ctx: FrameworkCtx, fp: str, scan: _FileScan, line: int, written: Any) -> str | None:
        """The path or the prefix that an argument of a router's call is; one that is written there is noted."""
        text = tsast.unwrap(written)
        if text is not None and tsast.string_value(text) is not None:
            scan.path_texts.add((text.start_point[0] + 1, tsast.txt(text), line))
        return ts_index(ctx).string(fp, written)

    def _read_call(self, ctx: FrameworkCtx, fp: str, scan: _FileScan, call: tsast.Call) -> None:
        method = call.method
        line = call.node.start_point[0] + 1
        obj = self._object_of(scan, call.receiver)
        if obj is not None and method in _VERBS and len(call.args) >= 2:
            path = self._path(ctx, fp, scan, line, call.args[0])
            if path is not None:
                scan.routes[obj].append(_Route(_VERBS[method], path, *_handler_of(call.args[1:]), line))
            return
        if obj is not None and method == "route" and call.args:
            if len(call.args) >= 2:  # Hono: app.route("/orders", orders)
                prefix = self._path(ctx, fp, scan, line, call.args[0])
                if prefix is not None:
                    scan.mounts.append((obj, prefix, call.args[1], line))
            elif (held := ts_index(ctx).value(fp, call.args[0])) is not None and held[1].type == "object":
                self._fastify_route(ctx, fp, scan, obj, held, line)  # app.route({ method, url, handler }), also by the name of a constant
            return
        if method in _VERBS and call.receiver is not None:  # obj.route("/x").get(h).post(h)
            base = tsast.as_call(call.receiver)
            while base is not None and base.method in _VERBS:
                base = tsast.as_call(base.receiver)
            if base is not None and base.method == "route" and len(base.args) == 1:
                robj = self._object_of(scan, base.receiver)
                path = self._path(ctx, fp, scan, line, base.args[0]) if robj is not None else None
                if robj is not None and path is not None and call.args:
                    scan.routes[robj].append(_Route(_VERBS[method], path, call.args[-1], call.args[:-1], line))
            return
        if obj is not None and method == "use" and call.args:
            prefix = self._path(ctx, fp, scan, line, call.args[0])
            rest = call.args[1:] if prefix is not None else call.args
            for arg in rest:
                child = arg
                inner = tsast.as_call(arg)
                if inner is not None and inner.method in ("routes", "middleware") and not inner.args:  # koa
                    child = inner.receiver
                scan.mounts.append((obj, prefix or "", child, line))
                scan.middleware.append(arg)
            return
        if obj is not None and method == "register" and call.args:  # Fastify: register(plugin, { prefix })
            opts = call.args[1] if len(call.args) > 1 else None
            prefix = self._path(ctx, fp, scan, line, tsast.object_value(opts, "prefix")) if opts is not None else None
            scan.installs.append((obj, call.args[0], 0))
            scan.mounts.append((obj, prefix or "", ("install", call.args[0], 0), line))
            return
        # installer: require("./routes")(app) / installRoutes(app) / routes.attach(router)
        for i, arg in enumerate(call.args):
            if (given := self._object_of(scan, arg)) is not None:
                scan.installs.append((given, call.callee, i))
                scan.mounts.append((given, "", ("install", call.callee, i), line))

    def _fastify_route(self, ctx: FrameworkCtx, fp: str, scan: _FileScan, obj: str, held: tuple[str, Any], line: int) -> None:
        idx, (at, opts) = ts_index(ctx), held
        written = tsast.object_value(opts, "url") or tsast.object_value(opts, "path")
        url = self._path(ctx, fp, scan, line, written) if at == fp else idx.string(at, written)
        mnode = tsast.object_value(opts, "method")
        methods = (
            [idx.string(at, mnode)]
            if mnode is not None and mnode.type != "array"
            else [idx.string(at, m) for m in (mnode.named_children if mnode is not None else [])]
        )
        for m in methods:
            if url is not None and m:
                scan.routes[obj].append(_Route(m.upper(), url, *_handler_of([opts]), line, at))

    def _function_param(self, ctx: FrameworkCtx, fp: str, callee: Any, argi: int) -> tuple[str, str] | None:
        """(file, parameter name) of the function *callee* names, for its argument at *argi*."""
        idx = ts_index(ctx)
        req = tsast._require_of(callee)
        if req is not None:
            tfile, exported, local = ctx.ts_module_file(req, fp), "default", None
        elif callee is not None and callee.type == "identifier":
            name = tsast.txt(callee)
            b = idx.module(fp).bindings.get(name)
            if b is not None:
                tfile, exported, local = ctx.ts_module_file(b.module, fp), b.imported, None
            else:
                tfile, exported, local = fp, None, name  # a function of this file
        else:
            return None
        if tfile is None:
            return None
        fn = None
        if exported is not None:
            info = idx.module(tfile)
            if exported == "default" and info.default_export is None:  # module.exports = function (app) {...}
                fn = info.default_node
            else:
                found = idx.export(tfile, exported)
                if found is None or found[1] == "*":
                    return None
                tfile, local = found
        if fn is None:
            root = idx.tree(tfile)
            fn = _function_named(root, local) if root is not None and local else None
        if fn is None or fn.type not in _FUNCTIONS:
            return None
        names = _parameter_names(fn)
        return (tfile, names[argi]) if argi < len(names) and names[argi] else None

    # -- composition ---------------------------------------------------------------------------------------

    def _child_obj(self, ctx: FrameworkCtx, fp: str, scans: dict[str, _FileScan], expr: Any) -> Obj | None:
        idx = ts_index(ctx)
        if isinstance(expr, tuple):  # ("install", callee, arg index)
            target = self._function_param(ctx, fp, expr[1], expr[2])
            return self._known(scans, target)
        if expr is None:
            return None
        if expr.type == "identifier":
            name = tsast.txt(expr)
            if (own := self._known(scans, (fp, name))) is not None:
                return own
            target = idx.imported(fp, name)
        else:
            req = tsast._require_of(expr)
            tfile = ctx.ts_module_file(req, fp) if req is not None else None
            target = idx.export(tfile, "default") if tfile else None
        return self._known(scans, target)

    @staticmethod
    def _known(scans: dict[str, _FileScan], target: Obj | None) -> Obj | None:
        scan = scans.get(target[0]) if target is not None else None
        if target is None or scan is None:
            return None
        name = scan.same.get(target[1], target[1])
        return (target[0], name) if name in scan.objects else None

    def _prefixes(self, ctx: FrameworkCtx) -> dict[Obj, dict[tuple[str, bool], tuple[str, ...]]]:
        """Router object -> (prefix, prefix unresolved?) -> the files of the tests that alone serve it there."""
        scans = self._scans(ctx)
        children: dict[Obj, list[tuple[str, Obj, str]]] = defaultdict(list)
        mounted: dict[Obj, bool] = {}  # -> whether only tests mount it
        for fp, scan in scans.items():
            for parent, prefix, expr, _line in scan.mounts:
                child = self._child_obj(ctx, fp, scans, expr)
                if child is not None and child != (fp, parent):
                    children[(fp, parent)].append((prefix, child, ctx.loaded_by_tests(fp)))
                    mounted[child] = mounted.get(child, True) and bool(ctx.loaded_by_tests(fp))
        out: dict[Obj, Ways[tuple[str, bool]]] = defaultdict(Ways)
        objs = [(fp, o) for fp, scan in scans.items() for o in sorted(scan.objects)]
        # what the application serves comes first: many tests that mount a router leave it its places
        queue: deque[tuple[Obj, str, bool, str]] = deque()
        of_tests: deque[tuple[Obj, str, bool, str]] = deque()
        for o in objs:
            is_app, test = o[1] in scans[o[0]].apps, ctx.loaded_by_tests(o[0])
            if o not in mounted or (is_app and mounted[o] and not ctx.test(o[0])):
                # an app, or anything with routes or mounts that nothing mounts: served at "/" (a bare Router() is likely mounted
                # somewhere this pass cannot see, and so is an app that only tests are seen to mount: its paths are marked)
                (of_tests if test else queue).append((o, "", not is_app or o in mounted, test))
        while queue or of_tests:
            o, pre, unknown, test = (queue or of_tests).popleft()
            if not out[o].add((pre, unknown), test, _MAX_PREFIXES):
                continue
            for prefix, child, in_a_test in children.get(o, ()):
                at = routes.join(pre, prefix) if pre or prefix else ""
                (of_tests if test or in_a_test else queue).append((child, at, unknown, test or in_a_test))
        for o in objs:  # a mount cycle nothing outside reaches
            if not out[o]:
                out[o].add(("", True), ctx.loaded_by_tests(o[0]), _MAX_PREFIXES)
        return {o: ways.places() for o, ways in out.items()}

    # -- endpoints / alive ---------------------------------------------------------------------------------

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        scans = self._scans(ctx)
        if not scans:
            return
        idx = ts_index(ctx)
        prefixes = self._prefixes(ctx)
        for fp, scan in scans.items():
            for obj, rlist in scan.routes.items():
                for (prefix, unknown), tests in prefixes[fp, obj].items():
                    for r in rlist:
                        # router.get("/") under app.use("/orders", router) serves /orders
                        full = (prefix if r.path in ("/", "") else routes.join(prefix, r.path)) if prefix else r.path
                        handler = idx.handler(r.of_file or fp, r.handler)
                        meta: dict[str, object] = {"raw_path": full, "router": obj}
                        if unknown:
                            meta["prefix_dynamic"] = True
                        seen: set[str] = set()
                        for form in routes.colon_forms(full):  # an optional part serves two shapes
                            path = routes.canonical(form, "colon")
                            if routes.match_key(path) in seen:
                                continue
                            seen.add(routes.match_key(path))
                            sure = idx.is_sure(r.handler)
                            yield EndpointHit(r.method, path, handler.id if handler else None, fp, r.line, self.id, meta, sure, tests)

    def path_texts(self, ctx: FrameworkCtx) -> dict[str, set[tuple[int, str]]]:
        """But for the prefix of what is no router of the project: ``app.use("/orders", createProxyMiddleware())`` asks for the path elsewhere."""
        scans = self._scans(ctx)
        known = {
            fp: {line for _, _, child, line in scan.mounts if self._child_obj(ctx, fp, scans, child) is not None}
            for fp, scan in scans.items()
        }
        lines = {fp: known[fp] | {route.line for each in scan.routes.values() for route in each} for fp, scan in scans.items()}
        return {fp: {(line, text) for line, text, call in scan.path_texts if call in lines[fp]} for fp, scan in scans.items()}

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots: dict[str, str] = {}
        idx = ts_index(ctx)
        for fp, scan in self._scans(ctx).items():
            exprs = [(fp, m) for m in scan.middleware] + [
                (r.of_file or fp, m) for rl in scan.routes.values() for r in rl for m in r.middleware
            ]
            for at, expr in exprs:
                node = idx.handler(at, expr)
                if node is not None:
                    roots.setdefault(node.id, f"alive_framework: {self.id}: middleware")
        return roots


def _handler_of(given: list[Any]) -> tuple[Any, list[Any]]:
    """What a route gets behind its path: the handler, and what runs around it. Fastify takes both in an object, too:
    ``app.get("/x", { preHandler: [signedIn], handler: list })`` (https://fastify.dev/docs/latest/Reference/Routes/)."""
    options = [arg for arg in given if arg.type == "object"]
    hooks = [hook for one in options for name in _HOOKS if (hook := tsast.object_value(one, name)) is not None]
    around = [each for hook in hooks for each in (hook.named_children if hook.type == "array" else [hook])]
    last = given[-1]
    return tsast.object_value(last, "handler") if last.type == "object" else last, [
        *(arg for arg in given[:-1] if arg.type != "object"),
        *around,
    ]


def _given_back(scan: _FileScan, expr: Any) -> Any:
    """What a call was made on that gives this back: ``app`` for ``app.withTypeProvider().get("/orders", list)``. A Fastify app does so for the methods
    of the list, and each of the objects for a route."""
    passed: list[int] = []
    one = tsast.unwrap(expr)
    while one is not None and one.type == "call_expression":
        if one.id in scan.behind:
            one = scan.behind[one.id]
            break
        call = tsast.as_call(one)
        if call is None or call.receiver is None or not _gives_it_back(call):
            break
        passed.append(one.id)
        one = tsast.unwrap(call.receiver)
    scan.behind.update(dict.fromkeys(passed, one))
    return one


def _gives_it_back(call: tsast.Call) -> bool:
    if call.method == "route":
        return len(call.args) == 1 and call.args[0].type == "object"
    return call.method in _GIVE_THE_APP_BACK or (call.method in _VERBS and len(call.args) >= 2)


def _type_name(annotation: Any) -> str:
    """``Router`` for ``: express.Router<T>``."""
    return tsast.txt(annotation).lstrip(":").strip().split("<", 1)[0].rsplit(".", 1)[-1] if annotation is not None else ""


def _parameter_names(function: Any) -> list[str]:
    """Those of a function, in order; the empty one for a pattern."""
    params = function.child_by_field_name("parameters")
    if params is None:
        alone = function.child_by_field_name("parameter")  # ``app => ...``
        return [tsast.txt(alone)] if alone is not None and alone.type == "identifier" else []
    names = [p.child_by_field_name("pattern") for p in params.named_children if p.type in ("required_parameter", "optional_parameter")]
    names = names or [p for p in params.named_children if p.type == "identifier"]  # plain JS
    return [tsast.txt(name) if name is not None and name.type == "identifier" else "" for name in names]


def _function_named(root: Any, name: str) -> Any | None:
    """The function declaration, or the function / arrow a top-level ``const name =`` holds."""
    for node in root.named_children:
        decl = node.child_by_field_name("declaration") if node.type == "export_statement" else node
        if decl is None:
            continue
        if decl.type in ("function_declaration", "generator_function_declaration"):
            if tsast.txt(decl.child_by_field_name("name")) == name:
                return decl
        elif decl.type in ("lexical_declaration", "variable_declaration"):
            for d in decl.named_children:
                if d.type == "variable_declarator" and tsast.txt(d.child_by_field_name("name")) == name:
                    value = d.child_by_field_name("value")
                    if value is not None and value.type in ("arrow_function", "function_expression", "function"):
                        return value
    return None
