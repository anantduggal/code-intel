"""Express and the routers shaped like it (Hono, koa-router, Fastify): ``app.get("/orders/:id", handler)``.

A *router object* is a variable made by a router factory (``express()``, ``express.Router()``, ``Router()``,
``new Hono()``, ``new Router()``, ``Fastify()``), a parameter typed as one (``(router: Router) => ...``), or a
parameter of an exported function that another file calls with a router (``require("./routes")(app)``). Routes are
``obj.<verb>(path, ...handlers)`` with at least a path and a handler (``app.get("env")`` reads a setting) and
``obj.route(path).<verb>(handler)`` chains. Mounts are ``obj.use(prefix?, child)`` (Express, koa-router's
``child.routes()``), ``obj.route(prefix, child)`` (Hono) and ``obj.register(plugin, { prefix })`` (Fastify),
across files through imports, ``require`` and exports. Prefixes compose from the objects nothing mounts, at most
``_MAX_PREFIXES`` per object; a ``Router()`` nothing visibly mounts keeps its own paths, marked
``prefix_dynamic``, and so does what is mounted on something that cannot be read: ``createApp().route("/bills", bills)``.
A path is put together of constants (``ts_texts.py``), and a list of paths is each of them. Behind a part that is computed when the code
runs, ``app.use(process.env.BASE, orders)``, a route has the end that is known, and is marked in the same way.
A call that gives its app back stands for it, ``app.use(guard).get(...)``, and Hono's ``app.basePath("/api")`` for the app with
that path before each route.

Alive roots: route handlers (through their Endpoints) and the middleware handed to ``use`` and to routes.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any, NamedTuple, cast

from pipeline.frameworks import routes, tsast
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit, Ways
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.route_match import ANY
from pipeline.frameworks.ts_route_inputs import Inputs, Reader
from pipeline.frameworks.tsindex import LANG, ts_index
from pipeline.ts_scopes import binder, parameters
from pipeline.ts_texts import may_have, member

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
#: The methods of an app that give the same app back. Fastify's by its published types: FastifyInstance in
#: https://github.com/fastify/fastify/blob/main/types/instance.d.ts, with register.d.ts and route.d.ts. Hono's by
#: https://github.com/honojs/hono/blob/main/src/hono-base.ts, and ``mount``, which Hono 4 has; ``use`` and ``on`` are those of Express and Koa, too.
#: ``route`` does so where it gets an object or an app: Express' ``app.route("/orders")`` is a route.
_GIVE_THE_APP_BACK = frozenset(
    {
        *("use", "on", "onError", "notFound", "mount"),
        *("withTypeProvider", "register", "after", "ready", "route", "addSchema", "addHook", "addHttpMethod"),
        *("decorate", "decorateRequest", "decorateReply"),
        *("setNotFoundHandler", "setErrorHandler", "setGenReqId", "setChildLoggerFactory", "setReplySerializer", "setSchemaErrorFormatter"),
        *("setValidatorCompiler", "setSerializerCompiler", "setSchemaController"),
    }
)
#: What Fastify runs around a handler, one function or a list of them: https://fastify.dev/docs/latest/Reference/Routes/#options
_HOOKS = ("onRequest", "preParsing", "preValidation", "preHandler", "preSerialization", "onSend", "onResponse", "onError")
_MOUNT = frozenset({"route", "use"})  # the methods that put one app on another, behind a path
_MAX_PREFIXES = 8  # as for Django include(): bounded, so a mount cycle cannot multiply routes

_NOBODY = ""  # the object that stands for all that cannot be read: what is on it has an open front

Obj = tuple[str, str]  # (file, local name)
_FUNCTIONS = {"function_declaration", "function_expression", "function", "arrow_function", "generator_function_declaration"}


class _App(NamedTuple):
    """What an expression stands for: an object, and the path that Hono's ``basePath("/api")`` sets before each of its routes."""

    name: str
    base: str = ""

    def under(self, path: str) -> str:
        if not self.base or path in ("/", ""):
            return self.base or path
        return routes.join(self.base, path)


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
    calls: tsast.Calls = field(default_factory=tsast.Calls)
    objects: set[str] = field(default_factory=set)
    named: dict[str, dict[int, _App]] = field(default_factory=lambda: defaultdict(dict))  # a name -> what binds it, a block, a function or
    # 0 for the file -> what it stands for there: ``const server = app.withTypeProvider<Zod>()``
    turns: Counter[str] = field(default_factory=Counter)  # of a name -> how many objects have it
    parameters: dict[int, str] = field(default_factory=dict)  # the place of a parameter that is an app -> the object
    given: dict[int, Any] = field(default_factory=dict)  # those that are one by who calls the function
    made: dict[int, _App] = field(default_factory=dict)  # the expression that makes an object, or sets its base path -> what it stands for
    behind: dict[int, Any] = field(default_factory=dict)  # a call -> what it gives back: a chain of routes is gone along once
    routes: dict[str, list[_Route]] = field(default_factory=lambda: defaultdict(list))
    mounts: list[tuple[str, str, Any, int]] = field(default_factory=list)  # (parent obj, prefix, child expr, line)
    installs: list[tuple[str, Any, int]] = field(default_factory=list)  # (obj passed, callee expr, arg index)
    middleware: list[Any] = field(default_factory=list)  # handler expressions passed to use()
    apps: set[str] = field(default_factory=set)  # objects made by express() / Fastify() / new Hono(): served at /
    bases: set[int] = field(default_factory=set)  # the lines of the calls that set a base path
    path_texts: set[tuple[int, str, int]] = field(default_factory=set)  # the paths and prefixes with their line, and that of the call


def _save(inputs: Inputs, scan: _FileScan) -> list[object]:
    """Keep only what composition reads. Block bindings and temporary node IDs belong to the scan."""
    loc = inputs.location
    return [
        sorted(scan.objects),
        {n: bindings[0] for n, bindings in scan.named.items() if 0 in bindings},
        sorted(scan.parameters.items()),
        [
            [obj, [[r.method, r.path, loc(r.handler), list(map(loc, r.middleware)), r.line, r.of_file] for r in rows]]
            for obj, rows in scan.routes.items()
        ],
        [[parent, prefix, loc(child), line] for parent, prefix, child, line in scan.mounts],
        [[obj, loc(fn), arg] for obj, fn, arg in scan.installs],
        list(map(loc, scan.middleware)),
        sorted(scan.apps),
        sorted(scan.bases),
        sorted(scan.path_texts),
    ]


def _restore(inputs: Inputs, result: list, given: Mapping[int, tsast.Node] | None) -> _FileScan:
    expr = inputs.expression
    objects, names, params, handlers, mounts, installs, middle, apps, bases, texts = result
    return _FileScan(
        objects=set(objects),
        named={n: {0: _App(*app)} for n, app in names.items()},
        parameters=dict(params),
        given=dict(given or {}),
        routes={
            obj: [
                _Route(method, path, expr(handler), list(map(expr, middleware)), line, at)
                for method, path, handler, middleware, line, at in rows
            ]
            for obj, rows in handlers
        },
        mounts=[(parent, prefix, expr(child), line) for parent, prefix, child, line in mounts],
        installs=[(obj, expr(fn), arg) for obj, fn, arg in installs],
        middleware=list(map(expr, middle)),
        apps=set(apps),
        bases=set(bases),
        path_texts={(line, text, call) for line, text, call in texts},
    )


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
        inputs = Inputs(ctx)
        for fp in self._files(ctx):
            if idx.tree(fp) is None:
                continue
            scan = self._read(inputs, fp)
            if scan.objects:
                out[fp] = scan
        # Installer parameters: a function that is called with a router object, in another file (require("./routes")(app)) or in this one, routes on
        # that object. Installers can nest: a file is read again while there are more, and it has only so many parameters.
        grew = True
        while grew:
            grew, more = False, dict[str, dict[int, Any]]()
            for fp, scan in out.items():
                for _obj, callee, argi in scan.installs:
                    tfile, param = self._function_param(ctx, fp, callee, argi) or ("", None)
                    if param is not None and (tfile not in out or param.start_byte not in out[tfile].given | out[tfile].parameters):
                        more.setdefault(tfile, {})[param.start_byte] = param
            for tfile, params in more.items():
                out[tfile] = self._read(inputs, tfile, params | (out[tfile].given if tfile in out else {}))
                grew = True
        out.update(self._that_mount(ctx, out, inputs))
        ctx.file_cache.scans[self.id] = out
        return out

    def _that_mount(self, ctx: FrameworkCtx, found: Mapping[str, _FileScan], inputs: Inputs) -> dict[str, _FileScan]:
        """The files without an object of their own that mount one: ``createApp().route("/bills", bills)``, where another file makes both."""
        out: dict[str, _FileScan] = {}
        for fp in ctx.files(LANG):
            noted = ctx.noted(fp) if fp not in found else {}
            if _MOUNT.isdisjoint(noted.get("name_reads", ())):
                continue
            taken = (item["source"] for item in noted.get("imports", ()) if not item.get("type_only"))
            if any(ctx.ts_module_file(source, fp) in found for source in taken):
                scan = self._read(inputs, fp, may_mount=True)
                if scan.mounts:
                    out[fp] = scan
        return out

    def _read(self, inputs: Inputs, fp: str, given: Mapping[int, tsast.Node] | None = None, may_mount: bool = False) -> _FileScan:
        old, current = inputs.variants(fp)
        key = json.dumps([sorted(given or {}), may_mount])
        record = old.get(key)
        if isinstance(record, str):
            try:
                stamp, payload = record.split(":", 1)
                queries, result = json.loads(payload)
                if inputs.stamp(fp, key, payload, list(map(tuple, queries))) == stamp:
                    scan = _restore(inputs, result, given)
                    current[key] = record
                    return scan
            except (ValueError, TypeError, KeyError, IndexError, OverflowError, RecursionError):
                pass  # A damaged note must be replaced, including an invalid expression span.
        reader = Reader(inputs, fp)
        scan = self._scan(reader, fp, given, may_mount)
        queries = sorted(reader.read)
        payload = json.dumps([queries, _save(inputs, scan)], separators=(",", ":"))
        try:
            current[key] = inputs.stamp(fp, key, payload, queries) + ":" + payload
        except ValueError:
            pass  # An unavailable input cannot certify the next update.
        return scan

    def _scan(self, ctx: FrameworkCtx, fp: str, given: Mapping[int, Any] | None = None, may_mount: bool = False) -> _FileScan:
        scan = _FileScan(given=dict(given or {}))
        try:
            self._find_objects(ctx, fp, scan)
            if scan.objects or may_mount:
                for node in ts_index(ctx).find(fp, {"call_expression"}):
                    if (call := scan.calls[node]) is not None:
                        self._read_call(ctx, fp, scan, call)
            return scan
        finally:
            scan.calls.clear()

    def _find_objects(self, ctx: FrameworkCtx, fp: str, scan: _FileScan) -> None:
        idx = ts_index(ctx)
        # Partition one source-ordered walk. Optional and required parameters must stay interleaved.
        parameters: list[tsast.Node] = []
        groups: dict[str, list[tsast.Node]] = {
            "variable_declarator": [],
            "required_parameter": parameters,
            "optional_parameter": parameters,
            "assignment_expression": [],
            "expression_statement": [],
        }
        for node in idx.find(fp, set(groups)):
            groups[node.type].append(node)
        declarations = groups.pop("variable_declarator")
        mod = idx.module(fp, declarations=declarations, calls=scan.calls)
        declared = [
            (tsast.txt(name), name, value, _type_name(decl.child_by_field_name("type")))
            for decl in declarations
            if (name := decl.child_by_field_name("name")) is not None and name.type == "identifier"
            if (value := decl.child_by_field_name("value")) is not None
        ]
        del declarations
        params = [
            ident
            for param in parameters
            if _type_name(param.child_by_field_name("type")) in _TYPES and (ident := param.child_by_field_name("pattern")) is not None
        ]
        parameters.clear()
        for _, _, value, kind in declared:
            plugin = tsast.unwrap(value) if kind in _PLUGIN_TYPES else None
            params += _parameters(plugin)[:1] if plugin is not None and plugin.type in _FUNCTIONS else []
        for param in sorted(
            {ident.start_byte: ident for ident in (*params, *scan.given.values())}.values(), key=lambda ident: ident.start_byte
        ):
            around = binder(param, tsast.txt(param), idx.binds(fp)) if param.type == "identifier" else None
            if around is not None:  # that of a type, ``(app: Express) => void``, binds nothing
                app = self._new(scan, tsast.txt(param))
                scan.parameters[param.start_byte] = app.name
                scan.named[tsast.txt(param)][around.id] = app
        held: list[tuple[str, Any, Any]] = []  # a name, where it is declared or set, and its value there
        later = [
            (tsast.txt(left), left, node.child_by_field_name("right"), "")
            for node in groups.pop("assignment_expression")
            if (left := node.child_by_field_name("left")) is not None and left.type == "identifier"
        ]
        for name, at, written, _ in (*declared, *later):
            value = written
            while value is not None and value.type == "assignment_expression":  # var app = module.exports = express()
                value = value.child_by_field_name("right")
            self._make(ctx, fp, scan, mod, value, name)
            held.append((name, at, value))
        del declared, later
        for statement in groups.pop("expression_statement"):
            for value in statement.named_children[:1]:  # one that no variable holds: ``express().get("/orders", list).listen(80)``
                self._make(ctx, fp, scan, mod, value)
        if scan.objects:
            self._name_all(ctx, fp, scan, held)

    @staticmethod
    def _new(scan: _FileScan, name: str) -> _App:
        """An object of its own: of several with one name, as the ``app`` of each test in a file, each has its turn: ``app#2``."""
        scan.turns[name] += 1
        app = _App(name if scan.turns[name] == 1 else f"{name}#{scan.turns[name]}")
        scan.objects.add(app.name)
        return app

    def _make(self, ctx: FrameworkCtx, fp: str, scan: _FileScan, mod: tsast.ModuleInfo, value: Any, name: str = "") -> None:
        """Note the object that a value begins with the making of, by the name that is declared for it; one without a name by the call."""
        one, kind = tsast.unwrap(value), None
        while one is not None and (kind := self._factory(ctx, fp, mod, scan.calls, one)) is None:
            call = scan.calls[one]
            if call is None or (name and (one.type == "await_expression" or not (_gives_it_back(call) or _sets_a_base(scan, one)))):
                return  # ``const done = await Fastify().register(cors)`` is no app
            one = tsast.unwrap(call.receiver)
        if one is None or one.id in scan.made:
            return
        app = self._new(scan, name or f"{tsast.txt(cast(tsast.Call, scan.calls[one]).callee)}()")  # no variable can have it
        scan.made[one.id] = app
        if kind == "app":
            scan.apps.add(app.name)

    def _name_all(self, ctx: FrameworkCtx, fp: str, scan: _FileScan, held: list[tuple[str, Any, Any]]) -> None:
        """Note what each name stands for, also one that gets what a call gives back, ``const api = app.basePath("/api")``, for the block or the
        function that binds it. One that is given two apps, one after the other, is either: what is set on it stands open."""
        grew = True
        while grew:  # once in the order of the file, and once more to see that no other is found
            grew, left = False, list[tuple[str, Any, Any]]()
            for name, at, value in held:
                app = self._object_of(ctx, fp, scan, value) if _is_call(value) else None
                if app is None:
                    left.append((name, at, value))
                    continue
                grew = True
                known, place = scan.named[name], _place_of(binder(at, name, ts_index(ctx).binds(fp)))
                known[place] = app if known.get(place, app) == app else _App(_NOBODY)
            held = left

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
    def _factory(ctx: FrameworkCtx, fp: str, mod: tsast.ModuleInfo, calls: tsast.Calls, value: Any) -> str | None:
        """ "app" for express() / Fastify() / new Hono(), "router" for express.Router() / Router() / new
        Router() (koa-router); None for anything else. The callee must come from one of the packages."""
        call = calls[value]
        if call is None:
            return None
        callee = call.callee
        if callee.type == "member_expression":  # express.Router() / require("express").Router()
            if tsast.txt(callee.child_by_field_name("property")) != "Router":
                return None
            obj = callee.child_by_field_name("object")
            spec = tsast._require_of(obj, calls)
            if spec is None and obj is not None and obj.type == "identifier":
                b = mod.bindings.get(tsast.txt(obj))
                spec = b.module if b is not None and b.imported in ("default", "*") else None
            pkg = ctx.ts_package_of(spec, fp) if spec is not None else None
            return "router" if pkg in _PACKAGES else None
        spec = tsast._require_of(callee, calls)  # require("express")()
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

    def _object_of(self, ctx: FrameworkCtx, fp: str, scan: _FileScan, expr: Any) -> _App | None:
        """The object that an expression stands for: its name, another one of it, or a call that gives it back."""
        one = _given_back(scan, expr)
        if one is None:
            return None
        if one.type == "identifier":
            known = scan.named.get(tsast.txt(one))
            return known.get(_place_of(binder(one, tsast.txt(one), ts_index(ctx).binds(fp)))) if known is not None else None
        if one.id not in scan.made and _sets_a_base(scan, one):
            call = cast(tsast.Call, scan.calls[one])
            before = self._object_of(ctx, fp, scan, call.receiver)
            if before is not None:
                line = one.start_point[0] + 1
                path = self._paths(ctx, fp, scan, line, call.args[0])[0]
                scan.bases.add(line)
                scan.made[one.id] = _App(before.name, before.under(path))
        return scan.made.get(one.id)

    @staticmethod
    def _paths(ctx: FrameworkCtx, fp: str, scan: _FileScan, line: int, written: Any) -> list[str]:
        """The paths or the prefixes that an argument of a router's call is, with ANY where one is computed when the code runs; those that are
        written there are noted."""
        _note_paths(scan, line, written)
        return ts_index(ctx).texts(fp, written) or [ANY]

    def _add_route(
        self, scan: _FileScan, app: _App, method: str, paths: list[str], handler: Any, middleware: list[Any], line: int, of_file: str = ""
    ) -> None:
        """A route at each of the paths; at none of whose end nothing is known."""
        scan.routes[app.name] += [
            _Route(method, app.under(path), handler, middleware, line, of_file) for path in paths if not routes.is_unread(path)
        ]

    def _read_call(self, ctx: FrameworkCtx, fp: str, scan: _FileScan, call: tsast.Call) -> None:
        method = call.method
        line = call.node.start_point[0] + 1
        app = self._object_of(ctx, fp, scan, call.receiver)
        if app is not None and method in _VERBS and len(call.args) >= 2:
            paths, given = self._paths(ctx, fp, scan, line, call.args[0]), _handler_of(call.args[1:])
            self._add_route(scan, app, _VERBS[method], paths, *given, line)
            return
        if app is not None and method == "route" and len(call.args) == 1:
            held = ts_index(ctx).value(fp, call.args[0])
            if (
                held is not None and held[1].type == "object"
            ):  # Fastify: app.route({ method, url, handler }), also by the name of a constant
                self._fastify_route(ctx, fp, scan, app, held, line)
            return
        if method in _VERBS and call.receiver is not None:  # obj.route("/x").get(h).post(h)
            base = scan.calls[call.receiver]
            while base is not None and base.method in _VERBS:
                base = scan.calls[base.receiver]
            if base is not None and base.method == "route" and len(base.args) == 1:
                app = self._object_of(ctx, fp, scan, base.receiver)
                if app is not None and call.args:
                    paths = self._paths(ctx, fp, scan, line, base.args[0])
                    self._add_route(scan, app, _VERBS[method], paths, call.args[-1], call.args[:-1], line)
            return
        if method in _MOUNT and call.args and (app is not None or len(call.args) >= 2):
            self._read_mount(ctx, fp, scan, app, call, line)
            return
        if app is not None and method == "register" and call.args:  # Fastify: register(plugin, { prefix })
            prefix = self._prefix_of(ctx, fp, scan, line, call.args[1]) if len(call.args) > 1 else ""
            scan.installs.append((app.name, call.args[0], 0))
            scan.mounts.append((app.name, app.under(prefix), ("install", call.args[0], 0), line))
            return
        # installer: require("./routes")(app) / installRoutes(app) / routes.attach(router)
        for i, arg in enumerate(call.args):
            if (given := self._object_of(ctx, fp, scan, arg)) is not None:
                scan.installs.append((given.name, call.callee, i))
                scan.mounts.append((given.name, given.under(""), ("install", call.callee, i), line))

    def _read_mount(self, ctx: FrameworkCtx, fp: str, scan: _FileScan, app: _App | None, call: tsast.Call, line: int) -> None:
        """``app.use("/orders", guard, orders)``, and Hono's ``app.route("/orders", orders)``. On something that cannot be read, ``createApp()``,
        what is mounted has an open front: nothing serves it at "/". ``use`` begins with a path where the argument is a text or a list of them,
        and may where nothing is known of it, ``(app, config) => app.use(config.prefix, orders)``; else with a function that runs before the others."""
        idx, first = ts_index(ctx), call.args[0]
        may_be_one = len(call.args) > 1 and idx.is_unknown(fp, first) and self._object_of(ctx, fp, scan, first) is None
        has_path = call.method == "route" or idx.is_text(fp, first) or may_be_one
        if app is None and not has_path:  # ``server.use(app)`` says nothing of a path
            return
        prefixes = self._paths(ctx, fp, scan, line, call.args[0]) if has_path else [""]
        given = call.args[1:2] if call.method == "route" else call.args[1:] if has_path else call.args
        for arg in given:
            inner = scan.calls[arg]
            child = inner.receiver if inner is not None and inner.method in ("routes", "middleware") and not inner.args else arg  # koa
            begins = _given_back(scan, child)
            while _sets_a_base(scan, begins):  # it stands in the routes already: who mounts ``app.basePath("/api")`` mounts all of the app
                begins = _given_back(scan, cast(tsast.Call, scan.calls[begins]).receiver)
            known = self._object_of(ctx, fp, scan, begins)
            on, mounted = app or _App(_NOBODY), begins if known is None else ("app", known.name) if known.name != _NOBODY else None
            scan.mounts += [(on.name, on.under(prefix), mounted, line) for prefix in prefixes]
            if app is not None and call.method == "use":
                scan.middleware.append(arg)

    def _prefix_of(self, ctx: FrameworkCtx, fp: str, scan: _FileScan, line: int, options: Any) -> str:
        """The prefix in the options of Fastify's ``register``; ANY where they may hold one that cannot be read."""
        found = ts_index(ctx).value(fp, options)
        if found is None or found[1].type != "object" or ts_index(ctx).changes.is_written(*found, "prefix"):
            return ANY
        prefix = member(found[1], "prefix")
        if prefix is None:
            return ANY if may_have(found[1], "prefix") else ""
        if found[0] == fp:
            _note_paths(scan, line, prefix)
        return ts_index(ctx).text(found[0], prefix)

    def _fastify_route(self, ctx: FrameworkCtx, fp: str, scan: _FileScan, app: _App, held: tuple[str, Any], line: int) -> None:
        idx, (at, opts) = ts_index(ctx), held
        written = tsast.object_value(opts, "url") or tsast.object_value(opts, "path")
        paths = self._paths(ctx, fp, scan, line, written) if at == fp else idx.texts(at, written) or [ANY]
        mnode = tsast.object_value(opts, "method")
        methods = (
            [idx.string(at, mnode)]
            if mnode is not None and mnode.type != "array"
            else [idx.string(at, m) for m in (mnode.named_children if mnode is not None else [])]
        )
        for m in methods:
            if m:
                self._add_route(scan, app, m.upper(), paths, *_handler_of([opts]), line, at)

    def _function_param(self, ctx: FrameworkCtx, fp: str, callee: Any, argi: int) -> tuple[str, Any] | None:
        """(file, parameter) of the function that *callee* is or names where it stands, for its argument at *argi*."""
        idx, callee = ts_index(ctx), tsast.unwrap(callee)
        if callee is None:
            return None
        tfile, fn = fp, callee if callee.type in _FUNCTIONS else None
        req = tsast._require_of(callee)
        if req is not None:
            tfile, fn = self._exported_function(ctx, ctx.ts_module_file(req, fp), "default")
        elif callee.type == "identifier":
            name = tsast.txt(callee)
            around, b = binder(callee, name, idx.binds(fp)), idx.module(fp).bindings.get(name)
            if around is None and b is not None:
                tfile, fn = self._exported_function(ctx, ctx.ts_module_file(b.module, fp), b.imported)
            else:
                fn = _function_named(around if around is not None else idx.tree(fp), name)
        params = _parameters(fn) if fn is not None and fn.type in _FUNCTIONS else []
        return (tfile, params[argi]) if argi < len(params) and params[argi].type == "identifier" else None

    @staticmethod
    def _exported_function(ctx: FrameworkCtx, tfile: str | None, exported: str) -> tuple[str, Any]:
        """(file, function) behind an export of a file; None for one that is no function there."""
        idx = ts_index(ctx)
        info = idx.module(tfile) if tfile is not None else None
        if tfile is None or info is None:
            return "", None
        if exported == "default" and info.default_export is None:  # module.exports = function (app) {...}
            return tfile, info.default_node
        found = idx.export(tfile, exported)
        if found is None or found[1] == "*":
            return tfile, None
        root = idx.tree(found[0])
        return found[0], _function_named(root, found[1]) if root is not None else None

    # -- composition ---------------------------------------------------------------------------------------

    def _child_obj(self, ctx: FrameworkCtx, fp: str, scans: dict[str, _FileScan], expr: Any) -> Obj | None:
        idx = ts_index(ctx)
        if isinstance(expr, tuple):  # ("app", an object of this file), ("install", callee, arg index)
            if expr[0] == "app":
                return (fp, expr[1])
            tfile, param = self._function_param(ctx, fp, expr[1], expr[2]) or ("", None)
            name = scans[tfile].parameters.get(param.start_byte) if param is not None and tfile in scans else None
            return (tfile, name) if name is not None else None
        if expr is None:
            return None
        if expr.type == "identifier":
            name = tsast.txt(expr)
            if binder(expr, name, idx.binds(fp)) is not None:  # one of a block or a function, and no app that is known
                return None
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
        app = scan.named.get(target[1], {}).get(_place_of(None))
        return (target[0], app.name) if app is not None else None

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
        for fp, scan in scans.items():
            if _NOBODY in scan.routes or any(parent == _NOBODY for parent, *_ in scan.mounts):
                test = ctx.loaded_by_tests(fp)
                (of_tests if test else queue).append(((fp, _NOBODY), "", True, test))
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
                        full, is_open = routes.known_end(full)
                        full = full or "/" if is_open else full
                        handler = idx.handler(r.of_file or fp, r.handler)
                        meta: dict[str, object] = {"raw_path": full, "router": obj.partition("#")[0]}
                        if unknown or is_open:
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
        lines = {fp: known[fp] | scan.bases | {route.line for each in scan.routes.values() for route in each} for fp, scan in scans.items()}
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


def _note_paths(scan: _FileScan, line: int, written: Any) -> None:
    given = tsast.unwrap(written)
    for each in given.named_children if given is not None and given.type == "array" else [given]:
        text = tsast.unwrap(each)
        if text is not None and tsast.string_value(text) is not None:
            scan.path_texts.add((text.start_point[0] + 1, tsast.txt(text), line))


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
    """What a call was made on that gives this back: ``app`` for ``app.withTypeProvider().get("/orders", list)``. An app does so for the methods
    of the list, and each of the objects for a route."""
    passed: list[int] = []
    one = tsast.unwrap(expr)
    while one is not None and one.type == "call_expression":
        if one.id in scan.behind:
            one = scan.behind[one.id]
            break
        call = scan.calls[one]
        if call is None or call.receiver is None or not _gives_it_back(call):
            break
        passed.append(one.id)
        one = tsast.unwrap(call.receiver)
    scan.behind.update(dict.fromkeys(passed, one))
    return one


def _gives_it_back(call: tsast.Call) -> bool:
    if call.method == "route":
        return len(call.args) == 2 or (len(call.args) == 1 and call.args[0].type == "object")
    if call.method in _VERBS:  # but not ``app.get("env")``, a setting of Express
        return len(call.args) >= 2 or (len(call.args) == 1 and (call.method != "get" or call.args[0].type in _FUNCTIONS))
    return call.method in _GIVE_THE_APP_BACK


def _is_call(value: Any) -> bool:
    one = tsast.unwrap(value)
    return one is not None and one.type in ("call_expression", "new_expression", "await_expression")


def _place_of(around: Any) -> int:
    return around.id if around is not None else 0


def _sets_a_base(scan: _FileScan, expr: Any) -> bool:
    """Hono's ``app.basePath("/api")``: the same app, with a path before each route that is set on it: https://hono.dev/docs/api/routing#base-path"""
    call = scan.calls[expr] if expr is not None and expr.type == "call_expression" else None
    return call is not None and call.method == "basePath" and len(call.args) == 1 and call.receiver is not None


def _type_name(annotation: Any) -> str:
    """``Router`` for ``: express.Router<T>``."""
    return tsast.txt(annotation).lstrip(":").strip().split("<", 1)[0].rsplit(".", 1)[-1] if annotation is not None else ""


def _parameters(function: Any) -> list[Any]:
    """The names, or the patterns, of a function's parameters."""
    return [param.child_by_field_name("pattern") or param for param in parameters(function)]


def _function_named(root: Any, name: str) -> Any | None:
    """The function declaration, or the function / arrow that a ``const name =`` holds, which stands directly in a file or a block."""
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
