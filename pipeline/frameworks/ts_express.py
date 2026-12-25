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

from collections import Counter, defaultdict, deque
from collections.abc import Callable, Generator, Iterable, Mapping, Set
from dataclasses import dataclass, field
from typing import Any, NamedTuple, cast

from pipeline.frameworks import routes, tsast
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit, Ways
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.route_match import ANY
from pipeline.frameworks.tsindex import LANG, Instance, class_around, is_of_an_object, ts_index
from pipeline.ts_scopes import FUNCTIONS, binder, in_one_case_only, parameters
from pipeline.ts_texts import NAMES, may_have, member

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
_READS = frozenset({*_VERBS, *_MOUNT, "register", "listen"})  # those that are read
_MAY_BE_ONE = frozenset(
    {*NAMES, "member_expression", "call_expression", "new_expression", "await_expression", "ternary_expression", "binary_expression"}
)
_MAX_PREFIXES = 8  # as for Django include(): bounded, so a mount cycle cannot multiply routes

Obj = tuple[str, str]  # (file, local name)
_NOBODY: Obj = ("", "")  # the object that stands for all that cannot be read: what is on it has an open front
_ASKED = "="  # begins the name of the object that a question which is still open will be answered with; no variable is called so
_Question = Generator[tuple[str, Any], "_App | None", "_App | None"]
_FUNCTIONS = {"function_declaration", "function_expression", "function", "arrow_function", "generator_function_declaration"}


class _App(NamedTuple):
    """What an expression stands for: an object, and the path that Hono's ``basePath("/api")`` sets before each of its routes."""

    of: Obj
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
    objects: set[str] = field(default_factory=set)
    turns: Counter[str] = field(default_factory=Counter)  # of a name -> how many objects have it
    parameters: dict[tuple[str, int], str] = field(default_factory=dict)  # a parameter that is an app, and its function -> the object
    given: dict[int, Any] = field(default_factory=dict)  # the place of one that is an app by who calls the function -> its name there
    made: dict[int, _App] = field(default_factory=dict)  # an expression that makes an object -> that
    stands_for: dict[int | tuple[str, int], _App | None] = field(default_factory=dict)  # any other expression, or a name of this file or a
    # field and what binds it -> the same
    asked: set[str] = field(default_factory=set)  # those of them that are being asked for now
    behind: dict[int, Any] = field(default_factory=dict)  # a call -> what it gives back: a chain of routes is gone along once
    makers: dict[str, Any] = field(default_factory=dict)  # an object -> the expression that makes it
    astray: set[str] = field(default_factory=set)  # those that stand for the app of an object that nobody knows: their front is open
    copies: dict[tuple[str, int], tuple[_App, Obj]] = field(default_factory=dict)  # a call of a function that makes an app at each call, or
    # (field, a class or a ``new``) of a class that does -> the one that it gives, and the one that stands in the code: ``const app = createApp()``
    routes: dict[Obj, list[_Route]] = field(default_factory=lambda: defaultdict(list))
    mounts: list[tuple[Obj, str, Any, int]] = field(default_factory=list)  # (parent obj, prefix, child expr, line)
    installs: list[tuple[Any, int]] = field(default_factory=list)  # (callee expr, arg index)
    middleware: list[Any] = field(default_factory=list)  # handler expressions passed to use()
    apps: set[str] = field(default_factory=set)  # objects made by express() / Fastify() / new Hono(): served at /
    started: set[Obj] = field(default_factory=set)  # those that code of the file starts: ``app.listen(80)``
    bases: set[int] = field(default_factory=set)  # the lines of the calls that set a base path
    path_texts: set[tuple[int, str, int]] = field(default_factory=set)  # the paths and prefixes with their line, and that of the call


class ExpressPlugin(BaseFrameworkPlugin):
    id = "express"
    display_name = "Express (and Hono, koa-router, Fastify)"
    languages = frozenset({LANG})

    def applies(self, ctx: FrameworkCtx) -> bool:
        return any(scan.objects or scan.routes or scan.mounts for scan in self._scans(ctx).values())

    # -- per-file scan -------------------------------------------------------------------------------------

    def _scans(self, ctx: FrameworkCtx) -> dict[str, _FileScan]:
        cached = ctx.file_cache.scans.get(self.id)
        if cached is not None:
            return cast(dict[str, _FileScan], cached)
        idx, out = ts_index(ctx), dict[str, _FileScan]()
        for fp in self._files(ctx):
            if idx.tree(fp) is not None:
                self._declare(ctx, out, fp, {})
        to_read = dict.fromkeys([*out, *self._that_take_one(ctx, out)])
        # A function that is called with a router object, in another file (require("./routes")(app)) or in this one, routes on that object. Such calls
        # can nest: what may know one more parameter is read again while there are more, and a file has only so many.
        while to_read:
            for fp in to_read:
                if fp in out:
                    out[fp].stands_for = {}
            for fp in to_read:
                self._read(ctx, out, fp)
            more: dict[str, dict[int, Any]] = {}
            for fp in list(out):
                for callee, argi in out[fp].installs:
                    tfile, param = self._function_param(ctx, fp, callee, argi) or ("", None)
                    if param is not None and (tfile not in out or param.start_byte not in out[tfile].given):
                        more.setdefault(tfile, {})[param.start_byte] = param
            for tfile, params in more.items():
                self._declare(ctx, out, tfile, params | (out[tfile].given if tfile in out else {}))
            again = idx.that_see(more)  # what another file knows of these is as it was
            to_read = [fp for fp in out if fp in again]
        ctx.file_cache.scans[self.id] = out
        return out

    def _that_take_one(self, ctx: FrameworkCtx, found: Mapping[str, _FileScan]) -> list[str]:
        """The files that set routes or mounts on what they take from one of these: ``import { app } from "./app"``, also through a file that hands
        it on, and from there again."""
        holders, taking, left = set(found), list[str](), dict[str, tuple[set[str], bool]]()
        for fp in ctx.files(LANG):
            noted = ctx.noted(fp) if fp not in found else {}
            imports = [item for item in noted.get("imports", ()) if not item.get("type_only")]
            reads = not _READS.isdisjoint(noted.get("name_reads", ()))
            sources = {item["source"] for item in imports if reads or item.get("reexport")}
            if sources:
                left[fp] = {file for source in sources if (file := ctx.ts_module_file(source, fp)) is not None}, reads
        grew = True
        while grew:
            grew = False
            for fp, (taken, reads) in list(left.items()):
                if not holders.isdisjoint(taken):
                    del left[fp]
                    holders.add(fp)
                    taking += [fp] if reads else []
                    grew = True
        return taking

    def _declare(self, ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str, given: Mapping[int, Any]) -> _FileScan:
        """Note the objects that a file makes, by the names that are given them, and the parameters that are one: by their type, by the type of
        the variable that holds the function, and those *given* by who calls it."""
        idx = ts_index(ctx)
        mod = idx.module(fp)
        scan = scans[fp] = _FileScan(given=dict(given))
        params = [
            ident
            for param in idx.find(fp, {"required_parameter", "optional_parameter"})
            if _type_name(param.child_by_field_name("type")) in _TYPES and (ident := param.child_by_field_name("pattern")) is not None
        ]
        names: dict[int, str] = {}  # the call that makes an object -> the name that is given it
        for node in idx.find(fp, {"variable_declarator", "assignment_expression", "public_field_definition"}):
            target, value = (
                node.child_by_field_name(part) for part in ("left" if node.type == "assignment_expression" else "name", "value")
            )
            value = value or node.child_by_field_name("right")
            if target is not None and target.type == "member_expression":
                target = target.child_by_field_name("property")
            plugin = tsast.unwrap(value) if _type_name(node.child_by_field_name("type")) in _PLUGIN_TYPES else None
            params += _parameters(plugin)[:1] if plugin is not None and plugin.type in _FUNCTIONS else []
            while value is not None and value.type == "assignment_expression":  # var app = module.exports = express()
                value = value.child_by_field_name("right")
            one = tsast.unwrap(value)
            while (call := tsast.as_call(one)) is not None and self._factory(ctx, fp, mod, one) is None:
                one = tsast.unwrap(call.receiver)
            if call is not None and target is not None and target.type != "object_pattern":
                names.setdefault(call.node.id, tsast.txt(target))
        for param in sorted(
            {ident.start_byte: ident for ident in (*params, *scan.given.values())}.values(), key=lambda ident: ident.start_byte
        ):
            around = binder(param, tsast.txt(param), idx.binds(fp)) if param.type == "identifier" else None
            if around is not None:  # that of a type, ``(app: Express) => void``, binds nothing
                scan.parameters[tsast.txt(param), around.id] = self._new(fp, scan, tsast.txt(param)).of[1]
        for node in idx.find(fp, {"call_expression", "new_expression"}):
            kind = self._factory(ctx, fp, mod, node)
            if kind is not None:
                call = cast(tsast.Call, tsast.as_call(node))
                scan.made[node.id] = self._new(fp, scan, names.get(node.id) or f"{tsast.txt(call.callee)}()")  # no variable can have it
                scan.makers[scan.made[node.id].of[1]] = node
                if kind == "app":
                    scan.apps.add(scan.made[node.id].of[1])
        return scan

    def _read(self, ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str) -> None:
        """Note the routes and the mounts that a file sets on an object, one of its own or one that comes from elsewhere."""
        if fp not in scans:
            self._declare(ctx, scans, fp, {})
        scan = scans[fp]
        scan.behind, scan.routes, scan.mounts = {}, defaultdict(list), []
        scan.installs, scan.middleware, scan.bases, scan.path_texts = [], [], set(), set()
        for node in ts_index(ctx).find(fp, {"call_expression", "new_expression"}):
            call = tsast.as_call(node)
            if call is not None:
                self._read_call(ctx, scans, fp, call)

    @staticmethod
    def _new(fp: str, scan: _FileScan, name: str) -> _App:
        """An object of its own: of several with one name, as the ``app`` of each test in a file, each has its turn: ``app#2``."""
        scan.turns[name] += 1
        app = _App((fp, name if scan.turns[name] == 1 else f"{name}#{scan.turns[name]}"))
        scan.objects.add(app.of[1])
        return app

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

    def _object_of(self, ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str, expr: Any) -> _App | None:
        """The object that an expression stands for: the value is followed to the place that makes it, whatever way leads there, a name, an import, a
        field of a class, a function that gives it back. Of several nobody can say which: what is set on them stands open."""
        whole = tsast.unwrap(expr)
        if whole is None or whole.type not in _MAY_BE_ONE:  # a text, a function: most of what calls are given
            return None
        open_questions = [self._followed(ctx, scans, fp, expr)]  # one waits for the next: a way may lead through any number of functions
        answer: _App | None = None
        while open_questions:
            try:
                asked = open_questions[-1].send(answer)
            except StopIteration as done:
                answer = done.value
                open_questions.pop()
            else:
                open_questions.append(self._followed(ctx, scans, *asked))
                answer = None
        return answer

    def _followed(self, ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str, expr: Any) -> _Question:
        """One step of ``_object_of``: asks what another (file, expression) stands for, is sent the answer, and returns its own."""
        app = yield from self._at_its_place(ctx, scans, fp, expr)
        one = _given_back(scans[fp], expr)
        if app is None or one.type != "member_expression":
            return app
        return self._of_the_object(ctx, scans, fp, one, app, ts_index(ctx).instance_of(fp, tsast.unwrap(one.child_by_field_name("object"))))

    def _at_its_place(self, ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str, expr: Any) -> _Question:
        if fp not in scans:
            self._declare(ctx, scans, fp, {})
        scan, idx = scans[fp], ts_index(ctx)
        one = _given_back(scan, expr)
        if one is None or one.type not in _MAY_BE_ONE:
            return None
        if one.id in scan.made:
            return scan.made[one.id]
        file, home, key, place = fp, scan, cast(int | tuple[str, int], one.id), idx.place_of(fp, one)
        if place is not None:
            if place[0] not in scans:
                self._declare(ctx, scans, place[0], {})
            file, home, key = place[0], scans[place[0]], place[1:]
            if key in home.parameters:
                return _App((place[0], home.parameters[key]))
        if key in home.stands_for:
            known = home.stands_for[key]
            if known is None or not known.of[1].startswith(_ASKED) or known.of[1] in scans[known.of[0]].asked:
                return known  # else it was said of a question that was open then, and has its answer now
        if place is not None and idx.may_be_anothers(fp, one):
            home.stands_for[key] = _App(_NOBODY)
            return home.stands_for[key]
        itself = _App((file, f"{_ASKED}{key}"))
        home.stands_for[key] = itself
        home.asked.add(itself.of[1])
        app = yield from self._of_its_ways(ctx, scans, fp, one, itself)
        home.asked.discard(itself.of[1])
        home.stands_for[key] = app
        return app

    def _of_its_ways(self, ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str, one: Any, itself: _App) -> _Question:
        """What an expression is by the ways that lead to its value. Of two apps nobody can say which, and nor of one beside a way that cannot be
        read, ``options.app ?? express()``, or that sets a path before the same app, ``app = app.basePath("/v1")``. One that leads back to it, as
        ``app = guard(app)`` may, says nothing new."""
        scan = scans[fp]
        if _sets_a_base(one):
            call = cast(tsast.Call, tsast.as_call(one))
            before = yield fp, call.receiver
            if before is None:
                return None
            line = one.start_point[0] + 1
            scan.bases.add(line)
            return _App(before.of, before.under(self._paths(ctx, fp, scan, line, call.args[0])[0]))
        found, is_unread = dict[_App, tuple[str, Any]](), False
        for at, value in ts_index(ctx).made_of(fp, one):
            app = yield self._argument(ctx, scans, fp, one, at, value)
            if app is not None and app != itself:
                found[app] = at, value
            is_unread |= app is None and value.type in (*_MAY_BE_ONE, "subscript_expression") and tsast.txt(value) != "undefined"
        if all(app.of == itself.of for app in found):
            return None
        if len(found) > 1 or is_unread:
            return _App(_NOBODY)
        app, way = next(iter(found.items()))
        return self._given_by(ctx, scans, fp, one, *way, app)

    @staticmethod
    def _argument(ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str, one: Any, at: str, value: Any) -> tuple[str, Any]:
        """What to ask for in the place of a value that a function gives back: its own parameter is what this call gives it, ``secured(Router())``."""
        idx, call = ts_index(ctx), tsast.as_call(one) if one.type == "call_expression" else None
        made_by = idx.definition(fp, call.callee) if call is not None else None
        given = _given_back(scans[at], value) if at in scans else tsast.unwrap(value)
        if (
            call is None
            or made_by is None
            or given is None
            or given.type not in NAMES
            or binder(given, tsast.txt(given), idx.binds(at)) != made_by[1]
        ):
            return at, value
        names = [tsast.txt(param) for param in _parameters(made_by[1])]
        nth = names.index(tsast.txt(given)) if tsast.txt(given) in names else len(call.args)
        return (fp, call.args[nth]) if nth < len(call.args) else (at, value)

    def _given_by(self, ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str, one: Any, at: str, value: Any, app: _App) -> _App:
        """What a call or a getter gives, where its function gives *app* back as *value*. What the function makes is new each time; but what it makes in
        some cases only, ``if (!this.app) this.app = express()``, is the one that stands there: in a variable, or in a field of the object that it
        is asked of."""
        idx = ts_index(ctx)
        run = idx.run_for(fp, one)
        if run is None or app.of == _NOBODY:
            return app
        file, function, holder = run
        maker = scans[app.of[0]].makers.get(app.of[1])
        is_made_here = maker is not None and app.of[0] == file and function.start_byte <= maker.start_byte < function.end_byte
        put = _put_outside(maker, function, idx.binds(file)) if is_made_here else None
        into = tsast.unwrap(put.child_by_field_name("left")) if put is not None else None
        if is_made_here and (put is None or not (maker is None or in_one_case_only(maker) or _may_be_left(function, put))):
            return self._copy(scans, fp, ("", one.id), app, one)
        for field_of_this in (_given_back(scans[at], value) if at in scans else tsast.unwrap(value), into):
            if field_of_this is not None and is_of_an_object(field_of_this):
                held = idx.instance_of(fp, holder) if holder is not None else None
                return self._of_the_object(ctx, scans, file, field_of_this, app, held)
        return app

    def _of_the_object(
        self, ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str, member_of_it: Any, app: _App, held: Instance | None
    ) -> _App:
        """The app that an object has in a field, where its class makes one for each: ``class Orders extends Routes`` and ``class Bills extends
        Routes`` both set theirs on a ``this.router`` that ``Routes`` makes, and so may two instances of one. Of an object that nobody knows,
        ``makePart().router``, it is one that nobody can tell from the others."""
        place, name = ts_index(ctx).place_of(fp, member_of_it), tsast.txt(member_of_it.child_by_field_name("property"))
        maker = scans[app.of[0]].makers.get(app.of[1]) if app.of != _NOBODY else None
        made_in = class_around(maker) if maker is not None else None
        if place is None or made_in is None or made_in.id != place[2]:  # it was handed one
            return app
        if held is None or not held.is_known:
            scans[app.of[0]].astray.add(app.of[1])
            return _App(_NOBODY)
        if held.of.id != made_in.id:
            app = self._copy(scans, held.file, (name, held.of.id), app, maker)
        return self._copy(scans, held.made_in, (name, held.made_by.id), app, held.made_by) if held.made_by is not None else app

    def _copy(self, scans: dict[str, _FileScan], fp: str, key: tuple[str, int], app: _App, maker: Any) -> _App:
        """One of the apps that a function or a class makes at each call; what is set on *app*, the one in its code, is served on each."""
        if fp not in scans:
            return app
        scan, inner = scans[fp], app.of
        known = scan.copies.get(key)
        copy = known[0] if known is not None else self._new(fp, scan, inner[1].partition("#")[0])
        scan.copies[key] = copy, inner  # the names of the other file are given anew when more is known of it
        scan.makers[copy.of[1]] = maker
        if inner[1] in scans[inner[0]].apps:
            scan.apps.add(copy.of[1])
        return _App(copy.of, app.base)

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
        scan.routes[app.of] += [
            _Route(method, app.under(path), handler, middleware, line, of_file) for path in paths if not routes.is_unread(path)
        ]

    def _read_call(self, ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str, call: tsast.Call) -> None:
        method, scan = call.method if call.node.type == "call_expression" else None, scans[fp]
        line = call.node.start_point[0] + 1
        app = self._object_of(ctx, scans, fp, call.receiver) if method in _READS else None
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
            base = tsast.as_call(call.receiver)
            while base is not None and base.method in _VERBS:
                base = tsast.as_call(base.receiver)
            if base is not None and base.method == "route" and len(base.args) == 1:
                app = self._object_of(ctx, scans, fp, base.receiver)
                if app is not None and call.args:
                    paths = self._paths(ctx, fp, scan, line, base.args[0])
                    self._add_route(scan, app, _VERBS[method], paths, call.args[-1], call.args[:-1], line)
            return
        if method in _MOUNT and call.args and (app is not None or len(call.args) >= 2):
            self._read_mount(ctx, scans, fp, app, call, line)
            return
        if app is not None and method == "listen":
            scan.started.add(app.of)
            return
        if app is not None and method == "register" and call.args:  # Fastify: register(plugin, { prefix })
            prefix = self._prefix_of(ctx, fp, scan, line, call.args[1]) if len(call.args) > 1 else ""
            scan.installs.append((call.args[0], 0))
            scan.mounts.append((app.of, app.under(prefix), ("install", call.args[0], 0), line))
            return
        # installer: require("./routes")(app) / installRoutes(app) / routes.attach(router)
        # the function before its arguments, for most calls are of none of the project's: ``expect(app)``
        idx, has_candidates = ts_index(ctx), any(arg.type in _MAY_BE_ONE for arg in call.args)
        to = idx.definition(fp, call.callee) if has_candidates and idx.may_be_ours(fp, call.callee) else None
        for i, arg in enumerate(call.args) if to is not None else ():
            if self._nth_param(to, i) is not None and (given := self._object_of(ctx, scans, fp, arg)) is not None:
                scan.installs.append((call.callee, i))
                scan.mounts.append((given.of, given.under(""), ("install", call.callee, i), line))

    def _read_mount(self, ctx: FrameworkCtx, scans: dict[str, _FileScan], fp: str, app: _App | None, call: tsast.Call, line: int) -> None:
        """``app.use("/orders", guard, orders)``, and Hono's ``app.route("/orders", orders)``. On something that cannot be read, ``createApp()``,
        what is mounted has an open front: nothing serves it at "/". ``use`` begins with a path where the argument is a text or a list of them,
        and may where nothing is known of it, ``(app, config) => app.use(config.prefix, orders)``; else with a function that runs before the others."""
        idx, scan, first = ts_index(ctx), scans[fp], call.args[0]
        may_be_one = len(call.args) > 1 and idx.is_unknown(fp, first) and self._object_of(ctx, scans, fp, first) is None
        has_path = call.method == "route" or idx.is_text(fp, first) or may_be_one
        if app is None and not has_path:  # ``server.use(app)`` says nothing of a path
            return
        prefixes = self._paths(ctx, fp, scan, line, call.args[0]) if has_path else [""]
        given = call.args[1:2] if call.method == "route" else call.args[1:] if has_path else call.args
        for arg in given:
            inner = tsast.as_call(arg)
            child = inner.receiver if inner is not None and inner.method in ("routes", "middleware") and not inner.args else arg  # koa
            begins = _given_back(scan, child)
            while _sets_a_base(begins):  # it stands in the routes already: who mounts ``app.basePath("/api")`` mounts all of the app
                begins = _given_back(scan, cast(tsast.Call, tsast.as_call(begins)).receiver)
            on = app or _App(_NOBODY)
            scan.mounts += [(on.of, on.under(prefix), begins, line) for prefix in prefixes]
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
        """(file, parameter) of the function, or of the constructor of the class, that *callee* is or names where it stands, for its argument at
        *argi*."""
        return self._nth_param(ts_index(ctx).definition(fp, callee), argi)

    @staticmethod
    def _nth_param(function: tuple[str, Any] | None, argi: int) -> tuple[str, Any] | None:
        tfile, fn = function or ("", None)
        if fn is not None and fn.type not in _FUNCTIONS:
            body = fn.child_by_field_name("body")
            fn = next(
                (
                    m
                    for m in body.named_children
                    if m.type == "method_definition" and tsast.txt(m.child_by_field_name("name")) == "constructor"
                ),
                None,
            )
        params = _parameters(fn) if fn is not None else []
        return (tfile, params[argi]) if argi < len(params) and params[argi].type == "identifier" else None

    # -- composition ---------------------------------------------------------------------------------------

    def _child_obj(self, ctx: FrameworkCtx, fp: str, scans: dict[str, _FileScan], expr: Any) -> Obj | None:
        if isinstance(expr, tuple):  # ("install", callee, arg index)
            tfile, param = self._function_param(ctx, fp, expr[1], expr[2]) or ("", None)
            around = binder(param, tsast.txt(param), ts_index(ctx).binds(tfile)) if param is not None else None
            name = scans[tfile].parameters.get((tsast.txt(param), around.id)) if around is not None and tfile in scans else None
            return (tfile, name) if name is not None else None
        app = self._object_of(ctx, scans, fp, expr)
        return app.of if app is not None and app.of != _NOBODY else None

    def _prefixes(self, ctx: FrameworkCtx) -> dict[Obj, dict[tuple[str, bool], tuple[str, ...]]]:
        """Router object -> (prefix, prefix unresolved?) -> the files of the tests that alone serve it there."""
        scans = self._scans(ctx)
        children: dict[Obj, list[tuple[str, Obj, str]]] = defaultdict(list)
        mounted: dict[Obj, bool] = {}  # -> whether only tests mount it
        put, handed = (
            defaultdict[Obj, list[tuple[Obj, str]]](list),
            defaultdict[Obj, list[tuple[Obj, str]]](list),
        )  # by a mount, to a parameter
        for fp, scan in [*scans.items()]:  # who asks for a child may come to a file that none was asked for
            for parent, prefix, expr, _line in scan.mounts:
                child = self._child_obj(ctx, fp, scans, expr)
                if child is not None and child != parent:
                    children[parent].append((prefix, child, ctx.loaded_by_tests(fp)))
                    mounted[child] = mounted.get(child, True) and bool(ctx.loaded_by_tests(fp))
                    (handed if isinstance(expr, tuple) else put)[child].append((parent, ctx.loaded_by_tests(fp)))
        # who hands an app to a function that puts what it is given on another one, ``add(server, "/orders", orders)``, has it put there
        todo = [child for child in put if child in handed]
        while todo:
            for given, test in handed.pop(todo.pop(), ()):
                children[_NOBODY].append(("", given, test))
                mounted[given] = mounted.get(given, True) and bool(test)
                todo += [given] if given in handed else []
        for fp, scan in scans.items():
            for name in scan.astray:
                children[_NOBODY].append(("", (fp, name), ctx.loaded_by_tests(fp)))
                mounted.setdefault((fp, name), bool(ctx.loaded_by_tests(fp)))
        copies: dict[Obj, list[Obj]] = defaultdict(list)
        for scan in scans.values():
            for copy, inner in scan.copies.values():
                copies[inner].append(copy.of)
        started = {of for scan in scans.values() for of in scan.started}
        todo = [*started]
        while todo:  # what the code of a class starts is each of its objects
            started |= {*(more := [copy for copy in copies.get(todo.pop(), ()) if copy not in started])}
            todo += more
        # one of several that the same code makes, for an object or a call, is no server because nobody is seen to mount it
        may_be_any = {copy for its_own in copies.values() for copy in its_own} - started
        may_be_any |= {(fp, o) for fp, scan in scans.items() for o, made_by in scan.makers.items() if _is_a_field(made_by)} - started
        grew = True
        while (
            grew
        ):  # where one of them is mounted, what is set in the function or the class is served wherever they are; that may be a copy, too
            grew = False
            for inner, its_own in [*copies.items()]:
                if any(copy in mounted or copy in started for copy in its_own):
                    mounted[inner] = mounted.get(inner, True) and all(mounted.get(copy, False) for copy in its_own)
                    for copy in its_own:
                        children[copy].append(("", inner, ""))
                    del copies[inner]
                    grew = True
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
                (of_tests if test else queue).append((o, "", not is_app or o in mounted or o in may_be_any, test))
        queue.append((_NOBODY, "", True, ""))  # a test that sets or mounts something on it says so itself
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
            in_a_test = tuple(filter(None, [ctx.loaded_by_tests(fp)]))
            for obj, rlist in scan.routes.items():
                for (prefix, unknown), served in prefixes[obj].items():
                    tests = served or in_a_test  # the application serves the app, and a test alone sets this route on it
                    for r in rlist:
                        # router.get("/") under app.use("/orders", router) serves /orders
                        full = (prefix if r.path in ("/", "") else routes.join(prefix, r.path)) if prefix else r.path
                        full, is_open = routes.known_end(full)
                        full = full or "/" if is_open else full
                        handler = idx.handler(r.of_file or fp, r.handler)
                        meta: dict[str, object] = {"raw_path": full, "router": obj[1].partition("#")[0]}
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
            for fp, scan in [*scans.items()]
        }
        out: dict[str, set[tuple[int, str]]] = {}
        for fp, of_mounts in known.items():
            scan = scans[fp]
            lines = of_mounts | scan.bases | {route.line for each in scan.routes.values() for route in each}
            out[fp] = {(line, text) for line, text, call in scan.path_texts if call in lines}
        return out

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
        call = tsast.as_call(one)
        if call is None or call.receiver is None or not _gives_it_back(call):
            break
        passed.append(one.id)
        one = tsast.unwrap(call.receiver)
    scan.behind.update(dict.fromkeys(passed, one))
    return one


def _put_outside(maker: Any, function: Any, binds: Callable[[Any], Set[str]]) -> Any | None:
    """The assignment by which a function puts what it makes where it outlives the call: into a field, or a variable around the function."""
    at = maker
    while at.parent is not None and at != function:
        if at.parent.type == "assignment_expression" and at.parent.child_by_field_name("right") == at:
            into = tsast.unwrap(at.parent.child_by_field_name("left"))
            around = binder(into, tsast.txt(into), binds) if into is not None and into.type in NAMES else None
            if around is None or not function.start_byte <= around.start_byte < function.end_byte:
                return at.parent
        at = at.parent
    return None


def _is_a_field(maker: Any) -> bool:
    """Whether what an expression makes goes into a field of each object of a class: ``app = express()`` in the class, ``this.app = express()``."""
    at = maker
    while at.parent is not None and at.parent.type not in FUNCTIONS and not at.parent.type.endswith(("_statement", "_block", "_body")):
        if at.parent.type == "assignment_expression" and at.parent.child_by_field_name("right") == at:
            into = tsast.unwrap(at.parent.child_by_field_name("left"))
            if into is not None and is_of_an_object(into):
                return True
        if at.parent.type == "public_field_definition":
            return all(c.type != "static" for c in at.parent.children)
        at = at.parent
    return False


def _may_be_left(function: Any, node: Any) -> bool:
    """Whether a function may give back before it comes to a place in it."""
    todo = [function.child_by_field_name("body")]
    while todo:
        one = todo.pop()
        if one is None or one.start_byte >= node.start_byte or one.type in FUNCTIONS:
            continue
        if one.type == "return_statement" and one.end_byte <= node.start_byte:
            return True
        todo += one.named_children
    return False


def _gives_it_back(call: tsast.Call) -> bool:
    if call.method == "route":
        return len(call.args) == 2 or (len(call.args) == 1 and call.args[0].type == "object")
    if call.method in _VERBS:  # but not ``app.get("env")``, a setting of Express
        return len(call.args) >= 2 or (len(call.args) == 1 and (call.method != "get" or call.args[0].type in _FUNCTIONS))
    return call.method in _GIVE_THE_APP_BACK


def _sets_a_base(expr: Any) -> bool:
    """Hono's ``app.basePath("/api")``: the same app, with a path before each route that is set on it: https://hono.dev/docs/api/routing#base-path"""
    call = tsast.as_call(expr) if expr is not None and expr.type == "call_expression" else None
    return call is not None and call.method == "basePath" and len(call.args) == 1 and call.receiver is not None


def _type_name(annotation: Any) -> str:
    """``Router`` for ``: express.Router<T>``."""
    return tsast.txt(annotation).lstrip(":").strip().split("<", 1)[0].rsplit(".", 1)[-1] if annotation is not None else ""


def _parameters(function: Any) -> list[Any]:
    """The names, or the patterns, of a function's parameters."""
    return [param.child_by_field_name("pattern") or param for param in parameters(function)]
