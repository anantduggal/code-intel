"""FastAPI and Flask: decorator routes on app / router objects, found by their constructor, not their name.

An object is a router when it is assigned from a known constructor (``X = APIRouter(prefix=...)``,
``bp = Blueprint("orders", __name__, url_prefix="/orders")``), or from a class of the project under one, in the file or in the
module it is imported from. A parameter is what its annotation says, or what the project's own calls give it.
Prefixes compose through ``include_router`` / ``register_blueprint`` calls anywhere in the repository, so a
handler's Endpoint carries the path a client actually calls. A prefix that is not a literal (``settings.API_V1``)
is left out and flagged (``prefix_dynamic``), and so is the beginning of all that stands on something unknown, or on a router
that nothing mounts where it can be seen.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from code_intel.constants import NodeKind
from code_intel.models import Node
from pipeline.frameworks import pynotes, routes
from pipeline.frameworks.base import AliveBase, BaseFrameworkPlugin, EndpointHit, Ways
from pipeline.frameworks.context import FrameworkCtx, local_name
from pipeline.frameworks.pyindex import py_index
from pipeline.frameworks.pynotes import FASTAPI_OBJECTS, FLASK_OBJECTS, Said
from pipeline.languages.of_file import is_python

_HTTP = ("get", "post", "put", "delete", "patch", "head", "options", "trace")


@dataclass(frozen=True)
class RouterObj:
    kind: str  # "app" | "router"
    ctor: str
    prefix: str  # own prefix (APIRouter(prefix=) / Blueprint(url_prefix=)); "" if none
    dynamic: bool = False


#: What nothing says: a route on it may stand anywhere
_UNKNOWN = RouterObj("router", "?", "", dynamic=True)
_STEPS = 4  # from a name to another name that has the object, at most

Found = tuple[tuple[str, str], RouterObj]  # (the file, the name that has it there), what it is


class _RouterFramework(BaseFrameworkPlugin):
    """Shared machinery over what ``pynotes.py`` reads in each file under the plug-in's id."""

    ctors: Mapping[str, str] = {}  # constructor simple name -> "app" | "router"
    prefix_kw = "prefix"  # the argument that gives a constructor the prefix
    mount_overrides_prefix = False  # Flask: register_blueprint(url_prefix=) replaces the blueprint's own
    packages: frozenset[str] = frozenset()
    legacy_names: frozenset[str] = frozenset()  # names accepted with no constructor in sight (backward compat)
    path_style = "brace"

    # -- objects -------------------------------------------------------------------------------------------

    def _objects(self, ctx: FrameworkCtx, file_path: str) -> dict[str, RouterObj]:
        cache = ctx.__dict__.setdefault(f"_{self.id}_objects", {})
        if file_path in cache:
            return cache[file_path]
        out: dict[str, RouterObj] = {}
        idx = py_index(ctx)
        for name, ctor, said, has_prefix in idx.web(file_path, self.id).get("objects", ()):
            prefix = idx.const_str(file_path, said) if has_prefix else ""
            out[name] = RouterObj(self.ctors[ctor], ctor, prefix or "", dynamic=prefix is None)
        for name, made_by, said, has_prefix, by_place in idx.web(file_path, self.id).get("made", ()):
            made = self._made(ctx, file_path, made_by, (file_path, said) if has_prefix else None, by_place)
            if made is not None:
                out[name] = made
        cache[file_path] = out
        return out

    def _made(self, ctx: FrameworkCtx, file_path: str, made_by: str, given: tuple[str, Said] | None, by_place: int) -> RouterObj | None:
        """The object of a class of the project under a known constructor, with the prefix that its ``__init__`` hands up: *given*, the
        file and the expression of the call, is only what the class gets. None for all that is no such class."""
        idx = py_index(ctx)
        cls = idx.resolve(file_path, made_by)
        classes = idx.lineage(cls) if cls is not None and cls.kind == NodeKind.CLASS else []
        above = (name for c in classes for name, written in ctx.base_refs(c) if name in self.ctors and idx.resolve(c.file_path, written) is None)
        ctor = next(above, None)
        if ctor is None:
            return None
        for c in classes:
            init = ctx.note(c.file_path, pynotes.inits).get(local_name(c))
            if init is not None:
                known, given = self._handed_up(c.file_path, init, given, by_place)
                by_place = 0
                if not known:
                    return RouterObj(self.ctors[ctor], ctor, "", dynamic=True)
        prefix = idx.const_str(*given) if given is not None else ""
        return RouterObj(self.ctors[ctor], ctor, prefix or "", dynamic=prefix is None)

    def _handed_up(self, file_path: str, init: Mapping[str, Any], given: tuple[str, Said] | None, by_place: int) -> tuple[bool, tuple[str, Said] | None]:
        """(whether it can be known, the prefix that an ``__init__`` hands to the class above) when it is *given* one itself."""
        takes = dict(init["takes"])
        if self.prefix_kw in init["sets"] or not init["calls"]:
            return False, None
        if self.prefix_kw in takes and given is None:
            if by_place > list(takes).index(self.prefix_kw):
                return False, None
            default = takes[self.prefix_kw]
            given = (file_path, default[0]) if default else None
        if self.prefix_kw not in init["gives"]:
            return init["gives_rest"] is not None, given if init["gives_rest"] and self.prefix_kw not in takes else None
        said = init["gives"][self.prefix_kw]
        if said is not None and said[:2] == ["name", self.prefix_kw] and self.prefix_kw in takes:
            return True, given
        return _names_in(said).isdisjoint(takes), (file_path, said)

    def _object_for(self, ctx: FrameworkCtx, file_path: str, ref: str, steps: int = _STEPS, inside: str = "") -> Found | None:
        """The router object that a name stands for: one of the file, an imported one, or what the name is given there, in the functions
        around *inside* where one of them has it as a parameter."""
        rows = ctx.note(file_path, pynotes.parameters).get(ref, ()) if inside else ()
        around = [row for row in rows if inside.startswith(f"{row[0]}.")]
        if around and (found := self._argument(ctx, file_path, ref, *around[-1], steps=steps)) is not None:
            return found
        own = self._objects(ctx, file_path)
        if ref in own:
            return (file_path, ref), own[ref]
        file, name = py_index(ctx).resolve_module_attr(file_path, ref) or (file_path, ref)
        obj = self._objects(ctx, file).get(name)
        return ((file, name), obj) if obj is not None else self._given(ctx, file, name, steps)

    def _given(self, ctx: FrameworkCtx, file: str, name: str, steps: int) -> Found | None:
        """What a name has that no known constructor made in its file."""
        idx = py_index(ctx)
        if steps <= 0:
            return None
        imported = idx.imports(file).get(name)
        if imported is not None and imported.attr == "current_app" and imported.module.partition(".")[0] in self.packages:
            return (file, name), RouterObj("app", "current_app", "")
        noted = {row[0]: row for row in idx.web(file, self.id).get("made", ())}.get(name)
        value = ["call", noted[1], noted[4]] if noted is not None else idx.module_value(file, name)
        if value is not None and value[0] == "call" and value[1]:
            made_by, by_place = value[1], int(value[2])
            obj = self._made(ctx, file, made_by, None, by_place)
            return ((file, name), obj) if obj is not None else self._returned(ctx, idx.resolve(file, made_by), steps - 1)
        if (other := ctx.note(file, pynotes.same_as).get(name)) is not None:
            return self._object_for(ctx, file, other, steps - 1)
        rows = ctx.note(file, pynotes.parameters).get(name, ())
        found = [self._argument(ctx, file, name, function, place, annotated, steps) for function, place, annotated in rows]
        return _one_of((file, name), found)

    def _is_app(self, ctx: FrameworkCtx, file: str, annotated: str | None) -> bool:
        """Whether an annotation names an app, the framework's or a class of the project under it."""
        if annotated is None:
            return False
        kind = self.ctors.get(annotated.rpartition(".")[2])
        made = self._made(ctx, file, annotated, None, 0) if kind is None else None
        return kind == "app" or (made is not None and made.kind == "app")

    def _returned(self, ctx: FrameworkCtx, function: Node | None, steps: int) -> Found | None:
        """The app that a function of the project gives back, ``create_app()``. A router from one is not known: its prefix may hang on the call."""
        if function is None or function.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or steps <= 0:
            return None
        file, found = function.file_path, list[Found | None]()
        back = ctx.note(file, pynotes.returns).get(local_name(function), {"says": None, "gives": []})
        if self._is_app(ctx, file, back["says"]):
            return (file, local_name(function)), RouterObj("app", back["says"], "")
        for row in back["gives"]:
            how, name = row or (None, "")
            if how == "call":
                kind = self.ctors.get(name.rpartition(".")[2])
                obj = RouterObj(kind, name, "") if kind is not None else self._made(ctx, file, name, None, 0)
                one = ((file, name), obj) if obj is not None else self._returned(ctx, py_index(ctx).resolve(file, name), steps - 1)
            else:
                one = self._object_for(ctx, file, name, steps - 1) if how == "name" else None
            found.append(one if one is not None and one[1].kind == "app" else None)
        return _one_of((file, local_name(function)), found)

    def _argument(self, ctx: FrameworkCtx, file: str, name: str, function: str, place: int, annotated: str | None, steps: int) -> Found | None:
        """What a function's parameter is: an app, where its annotation says so, else what pytest or every call of the project gives it."""
        if self._is_app(ctx, file, annotated):
            return (file, name), RouterObj("app", annotated or "", "")
        node = ctx.symbol(file, function)
        fixture = next((one for one in ctx.fixtures_of(node.id) if one.name == name), None) if node is not None else None
        if fixture is not None:
            return self._returned(ctx, fixture, steps - 1)
        calls = ctx.calls_to(node.id) if node is not None else {}
        found = [self._object_for(ctx, caller, given, steps - 1) if given else None
                 for caller, _, given in router_arguments(ctx, calls, function, name, place)]
        return _one_of((file, name), found)

    # -- mounts --------------------------------------------------------------------------------------------

    def _mounts(self, ctx: FrameworkCtx) -> dict[tuple[str, str], list[tuple[Found | None, str | None, bool, str]]]:
        """child object -> [(parent object, None for an unknown one, mount prefix, dynamic, the test's file that it stands in)] from every
        mount call in the repository."""
        cached = ctx.__dict__.get(f"_{self.id}_mounts")
        if cached is not None:
            return cached
        out: dict[tuple[str, str], list] = defaultdict(list)
        idx = py_index(ctx)
        for fp in ctx.files("python"):
            for on, mounted, said, has_prefix, function in idx.web(fp, self.id).get("mounts", ()):
                found = self._object_for(ctx, fp, mounted, inside=f"{function}.")
                child = found[0] if found is not None else idx.resolve_module_attr(fp, mounted)
                if child is not None:
                    prefix = idx.const_str(fp, said)
                    out[child].append((self._object_for(ctx, fp, on, inside=f"{function}."), prefix, has_prefix and prefix is None, ctx.loaded_by_tests(fp)))
        ctx.__dict__[f"_{self.id}_mounts"] = out
        return out

    def _served(self, ctx: FrameworkCtx, fp: str, key: tuple[str, str], obj: RouterObj) -> dict[tuple[str, bool], tuple[str, ...]]:
        """Every (prefix, dynamic) that an object is reachable under, with the files of the tests that alone serve
        there what stands in *fp*."""
        ways: Ways[tuple[str, bool]] = Ways()
        for prefix, dynamic, test in self._full_prefixes(ctx, key, obj):
            ways.add((prefix, dynamic), test or ctx.loaded_by_tests(fp))
        return ways.places()

    def _full_prefixes(self, ctx: FrameworkCtx, key: tuple[str, str], obj: RouterObj, depth: int = 0) -> list[tuple[str, bool, str]]:
        """Every (prefix, dynamic, the test's file that serves it so) an object is reachable under; one entry when it is never mounted, which a
        router is somewhere, only not where it can be seen."""
        mounts = self._mounts(ctx).get(key)
        if not mounts or depth > 6:
            return [(obj.prefix, obj.dynamic or obj.kind == "router" or bool(mounts), ctx.loaded_by_tests(key[0]))]
        out: list[tuple[str, bool, str]] = []
        for parent, mprefix, mdyn, in_a_test in mounts:
            own = obj.prefix
            if self.mount_overrides_prefix and mprefix is not None:
                own = ""
            if parent is None:
                parents = [("", True, "")]
            else:
                parents = self._full_prefixes(ctx, *parent, depth + 1) if parent[0] != key else [("", False, "")]
            for pprefix, pdyn, test in parents:
                out.append((routes.join(pprefix, mprefix or "", own), pdyn or mdyn or obj.dynamic, test or in_a_test))
        # de-duplicate, keep order
        seen: set[tuple[str, bool, str]] = set()
        return [p for p in out if not (p in seen or seen.add(p))]

    # -- endpoints -----------------------------------------------------------------------------------------

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        idx = py_index(ctx)
        for fp in ctx.files("python"):
            for recv, routes_, local, line, more in idx.web(fp, self.id).get("routes", ()):
                found = self._object_for(ctx, fp, recv, inside=local)
                if found is None:
                    imports_pkg = idx.imports_any(fp, self.packages)
                    if not imports_pkg and (recv not in self.legacy_names or self._claimed_elsewhere(ctx, fp, recv)):
                        continue
                    found = (fp, recv), _UNKNOWN
                handler = ctx.symbol(fp, local)
                for (prefix, dynamic), tests in self._served(ctx, fp, *found).items():
                    for method, raw in routes_:
                        full = routes.join(prefix, raw) if prefix else (raw if raw.startswith("/") else "/" + raw)
                        yield EndpointHit(
                            method=method,
                            path=routes.canonical(full, self.path_style),
                            handler_id=handler.id if handler else None,
                            file_path=fp,
                            line=line,
                            framework=self.id,
                            metadata={"raw_path": full, "router": recv, **({"prefix_dynamic": True} if dynamic else {}), **more},
                            tests=tests,
                        )

    def _claimed_elsewhere(self, ctx: FrameworkCtx, fp: str, recv: str) -> bool:
        return False


def _names_in(said: Said) -> set[str]:
    """The first part of each name in an expression."""
    if said is None or said[0] == "text":
        return set()
    if said[0] == "name":
        return {said[1].partition(".")[0]}
    parts = said[1] if said[0] == "format" else said[1:]
    return set().union(*(_names_in(part) for part in parts if isinstance(part, list)))


def _one_of(name: tuple[str, str], found: Iterable[Found | None]) -> Found | None:
    """The object that all of these are; one app or another serves a route at the same address. None where they differ, or one is unknown."""
    known = list(found)
    if not known or any(one is None for one in known):
        return None
    objects = {one[0]: one[1] for one in known if one is not None}
    if len(objects) == 1:
        return known[0]
    return (name, RouterObj("app", "?", "")) if all(obj.kind == "app" and not obj.dynamic for obj in objects.values()) else None


def router_arguments(ctx: FrameworkCtx, calls: Mapping[str, set[int]], function: str, name: str, place: int) -> Iterable[tuple[str, int, str | None]]:
    """The argument passed to one parameter at each known call to a router helper."""
    for caller, lines in calls.items():
        for line, by_place, by_name in ctx.note(caller, pynotes.handed).get(function.rpartition(".")[2], ()):
            if line in lines:
                yield caller, line, by_name.get(name) or (by_place[place] if place < len(by_place) else None)


class FastAPIPlugin(_RouterFramework):
    id = "fastapi"
    display_name = "FastAPI"
    ctors = FASTAPI_OBJECTS
    packages = frozenset({"fastapi"})
    legacy_names = frozenset({"router", "app"})
    alive_decorators = (
        ("alive_framework", r"@router\.(get|post|put|delete|patch)"),
        ("alive_framework", r"@app\.(get|post|put|delete|patch)"),
        ("alive_framework", r"@\w+\.(api_route|websocket|websocket_route)\s*\("),
        ("alive_framework", r"@\w+\.(exception_handler|middleware)\s*\("),
    )

    def _claimed_elsewhere(self, ctx: FrameworkCtx, fp: str, recv: str) -> bool:
        # A legacy-named receiver (``app``) in a file that builds a Flask app belongs to Flask
        return py_index(ctx).imports_any(fp, frozenset({"flask", "quart"}))


class FlaskPlugin(_RouterFramework):
    id = "flask"
    display_name = "Flask"
    ctors = FLASK_OBJECTS
    prefix_kw = "url_prefix"
    mount_overrides_prefix = True
    packages = frozenset({"flask", "quart"})
    path_style = "angle"
    alive_decorators = (
        ("alive_framework", r"@\w+\.route\s*\("),
        (
            "alive_framework",
            r"@\w+\.(before_request|after_request|teardown_request|teardown_appcontext|before_app_request"
            r"|after_app_request|teardown_app_request|errorhandler|app_errorhandler|register_error_handler"
            r"|context_processor|app_context_processor|url_value_preprocessor|url_defaults|app_url_defaults"
            r"|app_url_value_preprocessor|template_filter|app_template_filter|template_global|app_template_global"
            r"|template_test|app_template_test|shell_context_processor|before_serving|after_serving)\b",
        ),
    )
    alive_bases: Mapping[str, AliveBase] = {
        "MethodView": AliveBase("class-based view", frozenset({*_HTTP, "dispatch_request"})),
    }

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        yield from super().endpoints(ctx)
        yield from self._url_rules(ctx)

    def _url_rules(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        """``app.add_url_rule("/orders", view_func=OrderView.as_view("orders"))``."""
        idx = py_index(ctx)
        for fp in ctx.files("python"):
            for recv, rule, ref, methods, line in idx.web(fp, self.id).get("rules", ()):
                handler = idx.handler(fp, ref) if ref else None
                found = self._object_for(ctx, fp, recv)
                served = self._served(ctx, fp, *(found or ((fp, recv), _UNKNOWN)))
                if methods is None and handler is not None and handler.kind.value == "Class":
                    # MethodView collects the verbs its in-repo bases define too
                    methods = [name.upper() for name in idx.inherited_members(handler) if name in _HTTP] or ["ANY"]
                for (prefix, dynamic), tests in served.items():
                    full = routes.join(prefix, rule)
                    for method in methods or ["GET"]:
                        yield EndpointHit(
                            method=method.upper(), path=routes.canonical(full, "angle"),
                            handler_id=handler.id if handler else None, file_path=fp,
                            line=line, framework=self.id,
                            metadata={"raw_path": full, "router": recv, **({"prefix_dynamic": True} if dynamic else {})},
                            tests=tests,
                        )

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots = super().alive(ctx)
        # The app factory the ``flask`` CLI discovers by name
        idx = py_index(ctx)
        for node in ctx.symbols():
            if node.kind.value == "Function" and node.name in ("create_app", "make_app") and is_python(node):
                if idx.imports_any(node.file_path, self.packages):
                    roots.setdefault(node.id, "alive_framework: flask: app factory found by the flask CLI")
        return roots

