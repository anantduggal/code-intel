"""FastAPI and Flask: decorator routes on app / router objects, found by their constructor, not their name.

An object is a router when it is assigned from a known constructor (``X = APIRouter(prefix=...)``,
``bp = Blueprint("orders", __name__, url_prefix="/orders")``) in the file or in the module it is imported from.
Prefixes compose through ``include_router`` / ``register_blueprint`` calls anywhere in the repository, so a
handler's Endpoint carries the path a client actually calls. A prefix that is not a literal (``settings.API_V1``)
is left out and flagged (``prefix_dynamic``).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from pipeline.frameworks import routes
from pipeline.frameworks.base import AliveBase, BaseFrameworkPlugin, EndpointHit, Ways
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pyindex import py_index
from pipeline.frameworks.pynotes import FASTAPI_OBJECTS, FLASK_OBJECTS
from pipeline.languages.of_file import is_python

_HTTP = ("get", "post", "put", "delete", "patch", "head", "options", "trace")


@dataclass(frozen=True)
class RouterObj:
    kind: str  # "app" | "router"
    ctor: str
    prefix: str  # own prefix (APIRouter(prefix=) / Blueprint(url_prefix=)); "" if none
    dynamic: bool = False


class _RouterFramework(BaseFrameworkPlugin):
    """Shared machinery over what ``pynotes.py`` reads in each file under the plug-in's id."""

    ctors: Mapping[str, str] = {}  # constructor simple name -> "app" | "router"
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
        cache[file_path] = out
        return out

    def _object_for(self, ctx: FrameworkCtx, file_path: str, ref: str) -> tuple[tuple[str, str], RouterObj] | None:
        """The router object a decorator's receiver names, following one import."""
        own = self._objects(ctx, file_path)
        if ref in own:
            return (file_path, ref), own[ref]
        target = py_index(ctx).resolve_module_attr(file_path, ref)
        if target is not None and target[0] != file_path:
            obj = self._objects(ctx, target[0]).get(target[1])
            if obj is not None:
                return target, obj
        return None

    # -- mounts --------------------------------------------------------------------------------------------

    def _mounts(self, ctx: FrameworkCtx) -> dict[tuple[str, str], list[tuple[tuple[str, str] | None, str | None, bool, str]]]:
        """child object -> [(parent object, mount prefix, dynamic, the test's file that it stands in)] from every mount call in the repository."""
        cached = ctx.__dict__.get(f"_{self.id}_mounts")
        if cached is not None:
            return cached
        out: dict[tuple[str, str], list] = defaultdict(list)
        idx = py_index(ctx)
        for fp in ctx.files("python"):
            for on, mounted, said, has_prefix in idx.web(fp, self.id).get("mounts", ()):
                child = idx.resolve_module_attr(fp, mounted)
                if child is not None:
                    prefix = idx.const_str(fp, said)
                    out[child].append((idx.resolve_module_attr(fp, on), prefix, has_prefix and prefix is None, ctx.loaded_by_tests(fp)))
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
        """Every (prefix, dynamic, the test's file that serves it so) an object is reachable under; one entry when it is never mounted."""
        mounts = self._mounts(ctx).get(key)
        if not mounts or depth > 6:
            return [(obj.prefix, obj.dynamic, ctx.loaded_by_tests(key[0]))]
        out: list[tuple[str, bool, str]] = []
        for parent, mprefix, mdyn, in_a_test in mounts:
            own = obj.prefix
            if self.mount_overrides_prefix and mprefix is not None:
                own = ""
            if parent is not None and parent != key:
                pobj = self._objects(ctx, parent[0]).get(parent[1])
                parents = self._full_prefixes(ctx, parent, pobj, depth + 1) if pobj else [("", False, "")]
            else:
                parents = [("", False, "")]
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
                found = self._object_for(ctx, fp, recv)
                if found is None:
                    imports_pkg = idx.imports_any(fp, self.packages)
                    if not imports_pkg and (recv not in self.legacy_names or self._claimed_elsewhere(ctx, fp, recv)):
                        continue
                    found = (fp, recv), RouterObj("router", "?", "")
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
                served = self._served(ctx, fp, *found) if found else {("", False): tuple(filter(None, [ctx.loaded_by_tests(fp)]))}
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

