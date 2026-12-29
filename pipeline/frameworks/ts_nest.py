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

import hashlib
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import product
from typing import NamedTuple, Required, TypedDict

from pipeline.frameworks import routes, tsast
from pipeline.frameworks.base import BaseFrameworkPlugin, EndpointHit
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pynotes import PyFile
from pipeline.frameworks.ts_nest_apps import APP_WORD, Decorated, Front, NestApps, Prefix, Versioning, Versions, versions
from pipeline.frameworks.tsindex import LANG, TsIndex, ts_index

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


class _Path(TypedDict):
    controller: str
    method: str
    line: int
    verb: str
    full: str
    dynamic: bool


class _Front(TypedDict):
    module: str
    prefix: str
    excluded: list[tuple[str | None, str, int]]
    in_path: bool | None
    version_prefix: str
    default: list[str]


def _save(front: Front) -> _Front:
    version = front.versioning
    return _Front(
        module=front.module,
        prefix=front.prefix.text,
        excluded=[(verb, pattern.pattern, pattern.flags) for verb, pattern in front.prefix.excluded],
        in_path=version.in_path,
        version_prefix=version.prefix,
        default=list(version.default),
    )


def _restore(saved: _Front) -> Front:
    excluded = tuple((verb, re.compile(pattern, flags)) for verb, pattern, flags in saved["excluded"])
    version = Versioning(saved["in_path"], saved["version_prefix"], tuple(saved["default"]))
    return Front(Prefix(saved["prefix"], excluded), version, saved["module"])


class _Note(TypedDict, total=False):
    nest: Required[bool]
    app_words: Required[list[str]]
    classes: list[str]
    controller: bool
    module: bool
    declaration: str
    alive: list[list[str]]
    used: bool
    inputs: str
    paths: list[_Path]
    body_key: str
    fronts: list[_Front]


def _nest(file: PyFile) -> _Note:
    """Also keep negative answers. A service without a Nest import can still configure an app."""
    words = sorted({match[0].decode() for match in APP_WORD.finditer(file.source)})
    return _Note(nest=b"@nestjs/" in file.source, app_words=words)


def _declaration(classes: list[Decorated]) -> str:
    """Top-level bindings, constants and @Module options outside a module's own implementation.

    module_info also collects require() anywhere. Nested classes and factory methods can themselves supply
    modules. In those cases the whole file counts (factories are identified by NestApps during resolution).
    """
    if len(classes) != 1:
        return ""
    cls = classes[0][1]
    parent = cls.parent.parent if cls.parent.type == "export_statement" else cls.parent
    body = cls.child_by_field_name("body")
    if parent.type != "program" or parent.has_error or body is None or b"require" in body.text:
        return ""
    source = parent.text
    start, end = body.start_byte - parent.start_byte, body.end_byte - parent.start_byte
    return hashlib.sha256(source[:start] + b"{}" + source[end:]).hexdigest()


def _body_key(idx: TsIndex, fp: str, note: _Note, classes: list[Decorated]) -> str:
    """What a single controller says outside the bodies of its routed methods.

    Precompute only the two lookups covered here. module_info collects bindings even inside methods.
    Neither cache may give a later reader a syntax node from which it could reach a body.
    """
    if len(classes) != 1 or note.get("module") or note["app_words"]:
        return ""
    cls = classes[0][1]
    root = cls.parent.parent if cls.parent.type == "export_statement" else cls.parent
    body = cls.child_by_field_name("body")
    if root.type != "program" or root.has_error or body is None or b"require" in body.text:
        return ""
    info = idx.module(fp)
    if info.default_node is not None or info.named_nodes or idx.values(fp):
        return ""
    bindings = [(name, b.module, b.imported) for name, b in info.bindings.items()]
    digest = hashlib.sha256(json.dumps([bindings, info.default_export, list(info.named_exports.items()), info.hands_on]).encode())
    source = idx.ctx.source(fp)
    if source is None or source[root.start_byte : root.end_byte] != root.text:
        return ""
    start = 0
    for method in body.named_children:
        if method.type != "method_definition" or not any(tsast.decorator_call(d)[0] in _ROUTE_DECORATORS for d in tsast.decorators(method)):
            continue
        block = method.child_by_field_name("body")
        if block is None or any(n.is_named for n in tsast.walk(block, {"class"})):
            return ""
        digest.update((block.start_byte - start).to_bytes(8, "big"))
        digest.update(source[start : block.start_byte])
        start = block.end_byte
    if not start:
        return ""
    digest.update((len(source) - start).to_bytes(8, "big"))
    digest.update(source[start:])
    return digest.hexdigest()


class _Inputs(FrameworkCtx):
    """Which files the app and controller readers needed beyond the local declarations.

    Use the same trees as the other readers, but a fresh TsIndex so even an already resolved name records its inputs.
    """

    def __init__(self, ctx: FrameworkCtx) -> None:
        super().__init__(ctx.graph, ctx.roots, ctx.config, ctx.file_cache)
        self.used: set[str] = set()

    def source(self, graph_path: str) -> bytes | None:
        self.used.add(graph_path)
        return super().source(graph_path)

    def tree(self, graph_path: str, language: str = "python"):
        self.used.add(graph_path)
        return super().tree(graph_path, language)


def _inputs(ctx: FrameworkCtx, notes: dict[str, _Note]) -> str:
    """The inputs common to all controllers. A changed file gets a fresh File node, losing its 'used' bit.

    Class membership matters even without a decorator. All paths and import choices count, including an absent
    target that appears, a new file shadowing an index, and a new consumer writing into an imported constant.
    The reverse import graph also determines the callers of an app helper and who is only loaded by tests.
    """
    files = [
        [
            path,
            note["app_words"],
            note.get("classes"),
            note.get("declaration"),
            note.get("controller"),
            note.get("used"),
            note.get("body_key"),
            note.get("fronts"),
            [(item["source"], bool(item.get("type_only"))) for item in ctx.noted(path).get("imports", ())],
        ]
        for path, note in notes.items()
    ]
    loads = sorted((path, sorted(sources)) for path, sources in ctx._of_tests._loaded_by.items())
    inputs = [
        files,
        ctx.file_paths,
        sorted(ctx._ts_imports.items()),
        loads,
        sorted(ctx._of_tests.tests),
        sorted(ctx._of_tests.loaded_by_tests_alone),
    ]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


class NestPlugin(BaseFrameworkPlugin):
    id = "nestjs"
    display_name = "NestJS"
    languages = frozenset({LANG})

    def applies(self, ctx: FrameworkCtx) -> bool:
        return any(note["nest"] for note in self._notes(ctx).values())

    def _notes(self, ctx: FrameworkCtx) -> dict[str, _Note]:
        cached = ctx.__dict__.get("_nest_notes")
        if cached is None:
            cached = {fp: ctx.note(fp, _nest) for fp in ctx.files(LANG)}
            for fp, note in cached.items():
                if note["nest"] and "classes" not in note:
                    classes = self._classes(ctx, fp)
                    note["classes"] = [tsast.txt(cls.child_by_field_name("name")) for _, cls, _ in classes]
                    decorators = {name for _, _, decs in classes for name, _ in decs}
                    note["controller"] = "Controller" in decorators
                    note["module"] = "Module" in decorators
                    if note["module"]:
                        note["declaration"] = _declaration(classes)
                    note["alive"] = self._alive(classes)
            ctx.__dict__["_nest_notes"] = cached
        return cached

    @staticmethod
    def _classes(ctx: FrameworkCtx, fp: str) -> list[Decorated]:
        by_file = ctx.__dict__.setdefault("_nest_classes", {})
        if fp not in by_file:
            by_file[fp] = [
                (fp, cls, [tsast.decorator_call(d) for d in tsast.decorators(cls)])
                for cls in ts_index(ctx).find(fp, {"class_declaration", "abstract_class_declaration"})
            ]
        return by_file[fp]

    def _controllers(self, idx: TsIndex, classes: list[Decorated]) -> list[_Controller]:
        out = []
        for fp, cls, decs in classes:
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
        return out

    @staticmethod
    def _paths(idx, fp: str, args: list[tsast.Node], key: str | None) -> list[str]:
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
        notes = self._notes(ctx)
        controllers = {fp: note for fp, note in notes.items() if note.get("controller")}
        if not controllers:
            for note in notes.values():
                note.pop("used", None)
        else:
            signatures = {note.get("inputs") for note in controllers.values()}
            if None in signatures or signatures != {_inputs(ctx, notes)}:
                if not self._resolve_bodies(ctx, notes):
                    self._resolve(ctx, notes)
        if ctx.discard_unread_notes(_nest):
            for note in controllers.values():
                note.pop("inputs", None)
        for fp, note in controllers.items():
            tests = tuple(filter(None, [ctx.test(fp)]))
            for route in note.get("paths", ()):
                name, full = route["controller"], route["full"]
                handler = ctx.symbol(fp, f"{name}.{route['method']}")
                meta: dict[str, object] = {"controller": name, "raw_path": full}
                if route["dynamic"]:
                    meta["prefix_dynamic"] = True
                for path in dict.fromkeys(routes.canonical(form, "colon") for form in routes.colon_forms(full)):
                    yield EndpointHit(route["verb"], path, handler.id if handler else None, fp, route["line"], self.id, meta, tests=tests)

    @staticmethod
    def _routes(c: _Controller, fronts: list[Front]) -> list[_Path]:
        paths: list[_Path] = []
        for method in c.methods:
            served = [
                routes.join(front.prefix.before(method.verb, routes.join(*own) or "/"), version, *own)
                for front in fronts
                for version in front.versioning.parts(method.versions or c.versions)
                for own in product([front.module], c.paths, method.paths)
                if not routes.is_unread(own[-1])
            ]
            for full, is_open in dict.fromkeys(map(routes.known_end, served)):
                paths.append(
                    _Path(controller=c.name, method=method.name, line=method.line, verb=method.verb, full=full or "/", dynamic=is_open)
                )
        return paths

    def _resolve_bodies(self, ctx: FrameworkCtx, notes: dict[str, _Note]) -> bool:
        """Only the edited controllers, if the last resolution never looked inside them and still has the same inputs."""
        if ctx.previous is None or None in ctx.file_cache.sources.values():
            return False
        previous = ctx.previous.for_reader(_nest)
        read = _Inputs(ctx)
        idx = TsIndex(read)
        edited: list[Decorated] = []
        for fp, old in previous.items():
            note = notes.get(fp)
            if not note or not note.get("controller") or not old:
                return False
            key, fronts = old.get("body_key"), old.get("fronts")
            if not key or not fronts:
                return False
            classes = self._classes(ctx, fp)
            if _body_key(idx, fp, note, classes) != key:
                return False
            note.update(paths=[], body_key=key, fronts=fronts, used=True)
            edited.extend(classes)
        inputs = _inputs(ctx, notes)
        if any((previous.get(fp) or note).get("inputs") != inputs for fp, note in notes.items() if note.get("controller")):
            return False
        read.used.clear()
        controllers = self._controllers(idx, edited)
        if read.used or len(controllers) != len(previous):
            return False
        for c in controllers:
            note = notes[c.file]
            if "fronts" not in note:
                return False
            note["paths"] = self._routes(c, [_restore(front) for front in note["fronts"]])
            note["inputs"] = inputs
        return True

    def _resolve(self, ctx: FrameworkCtx, notes: dict[str, _Note]) -> None:
        read = _Inputs(ctx)
        classes: list[Decorated] = []
        # Keep this private index local. Caching it on read would make the two hold each other and all the trees.
        idx = TsIndex(read)
        for fp, note in notes.items():
            local = self._classes(ctx, fp) if note.get("classes") else []
            classes.extend(local)
            if note.get("declaration"):
                idx.module(fp)
                idx.values(fp)
            if note.get("controller"):
                # A stored row includes the order of the note's keys, even on a second edit.
                note.pop("used", None)
                note.pop("inputs", None)
                note.pop("fronts", None)
                note.pop("body_key", None)
                note["paths"] = []
                if key := _body_key(idx, fp, note, local):
                    note["body_key"] = key
        # The lookups above are covered by the declaration or body key. A deeper use of the tree or
        # even an unsuccessful search for a caller makes the whole file an input.
        read.used.clear()
        apps = NestApps(idx, classes, {fp: note["app_words"] for fp, note in notes.items() if note["app_words"]})
        for c in self._controllers(idx, classes):
            fronts = apps.fronts((c.file, c.name))
            notes[c.file].setdefault("paths", []).extend(self._routes(c, fronts))
            if "body_key" in notes[c.file]:
                notes[c.file]["fronts"] = [_save(front) for front in fronts]
        used = read.used | apps.factories
        for fp, note in notes.items():
            if fp in used:
                note.pop("body_key", None)
                note.pop("fronts", None)
            if fp in used or note.get("controller") or (note.get("module") and not note.get("declaration")):
                note["used"] = True
            else:
                note.pop("used", None)
        if used <= notes.keys():  # only TypeScript files have notes
            inputs = _inputs(ctx, notes)
            for note in notes.values():
                if note.get("controller"):
                    note["inputs"] = inputs

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots: dict[str, str] = {}
        for fp, note in self._notes(ctx).items():
            for name, reason in note.get("alive", ()):
                node = ctx.symbol(fp, name)
                if node is not None:
                    roots.setdefault(node.id, f"alive_framework: {self.id}: {reason}")
        return roots

    @staticmethod
    def _alive(classes: list[Decorated]) -> list[list[str]]:
        roots: list[list[str]] = []
        for _, cls, decs in classes:
            cname = tsast.txt(cls.child_by_field_name("name"))
            nest = [n for n, _ in decs if n in _CLASS_DECORATORS]
            if nest:
                roots.append([cname, f"@{nest[0]} class"])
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
                if reason:
                    roots.append([f"{cname}.{mname}", reason])
        return roots
