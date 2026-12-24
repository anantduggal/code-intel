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

from pipeline.frameworks import pyast, routes
from pipeline.frameworks.base import AliveBase, BaseFrameworkPlugin, EndpointHit
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pyindex import py_index
from pipeline.languages.of_file import is_python

_HTTP = ("get", "post", "put", "delete", "patch", "head", "options", "trace")


@dataclass(frozen=True)
class RouterObj:
    kind: str  # "app" | "router"
    ctor: str
    prefix: str  # own prefix (APIRouter(prefix=) / Blueprint(url_prefix=)); "" if none
    dynamic: bool = False


class _RouterFramework(BaseFrameworkPlugin):
    """Shared machinery; subclasses set the constructor table, decorator verbs and mount call."""

    ctors: Mapping[str, str] = {}  # constructor simple name -> "app" | "router"
    prefix_kw = "prefix"
    mount_call = ""  # "include_router" | "register_blueprint"
    mount_prefix_kw = "prefix"
    mount_overrides_prefix = False  # Flask: register_blueprint(url_prefix=) replaces the blueprint's own
    packages: frozenset[str] = frozenset()
    markers: tuple[bytes, ...] = ()
    legacy_names: frozenset[str] = frozenset()  # names accepted with no constructor in sight (backward compat)
    path_style = "brace"

    # -- objects -------------------------------------------------------------------------------------------

    def _objects(self, ctx: FrameworkCtx, file_path: str) -> dict[str, RouterObj]:
        cache = ctx.__dict__.setdefault(f"_{self.id}_objects", {})
        if file_path in cache:
            return cache[file_path]
        out: dict[str, RouterObj] = {}
        src = ctx.source(file_path)
        if src is not None and any(c.encode() in src for c in self.ctors):
            idx = py_index(ctx)
            root = idx.tree(file_path)
            if root is not None:
                # module level first, then assignments inside functions (``app = Flask(__name__)`` in create_app)
                for name, value in [(n, v) for n, v, _ in pyast.module_assignments(root)] + _nested_assignments(root):
                    call = pyast.as_call(value)
                    if call is None or call.func is None:
                        continue
                    ctor = call.func.rsplit(".", 1)[-1]
                    kind = self.ctors.get(ctor)
                    if kind is None or name in out:
                        continue
                    pnode = call.kwargs.get(self.prefix_kw)
                    prefix = idx.const_str(file_path, pnode) if pnode is not None else ""
                    out[name] = RouterObj(kind, ctor, prefix or "", dynamic=pnode is not None and prefix is None)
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

    def _mounts(self, ctx: FrameworkCtx) -> dict[tuple[str, str], list[tuple[tuple[str, str] | None, str, bool]]]:
        """child object -> [(parent object, mount prefix, dynamic)] from every mount call in the repository."""
        cached = ctx.__dict__.get(f"_{self.id}_mounts")
        if cached is not None:
            return cached
        out: dict[tuple[str, str], list] = defaultdict(list)
        needle = self.mount_call.encode()
        idx = py_index(ctx)
        for fp in ctx.files("python"):
            src = ctx.source(fp)
            if src is None or needle not in src:
                continue
            root = idx.tree(fp)
            if root is None:
                continue
            for node in pyast.walk(root, {"call"}):
                call = pyast.as_call(node)
                if call is None or call.func is None or not call.func.endswith("." + self.mount_call):
                    continue
                child_node = call.arg(0, "router" if self.mount_call == "include_router" else "blueprint")
                child_ref = pyast.dotted(child_node)
                if child_ref is None:
                    continue
                child = idx.resolve_module_attr(fp, child_ref)
                parent = idx.resolve_module_attr(fp, call.func.rsplit(".", 1)[0])
                if child is None:
                    continue
                pnode = call.kwargs.get(self.mount_prefix_kw)
                prefix = idx.const_str(fp, pnode) if pnode is not None else None
                dynamic = pnode is not None and prefix is None
                out[child].append((parent, prefix, dynamic))
        ctx.__dict__[f"_{self.id}_mounts"] = out
        return out

    def _full_prefixes(self, ctx: FrameworkCtx, key: tuple[str, str], obj: RouterObj, depth: int = 0) -> list[tuple[str, bool]]:
        """Every (prefix, dynamic) an object is reachable under; one entry when it is never mounted."""
        mounts = self._mounts(ctx).get(key)
        if not mounts or depth > 6:
            return [(obj.prefix, obj.dynamic)]
        out: list[tuple[str, bool]] = []
        for parent, mprefix, mdyn in mounts:
            own = obj.prefix
            if self.mount_overrides_prefix and mprefix is not None:
                own = ""
            if parent is not None and parent != key:
                pobj = self._objects(ctx, parent[0]).get(parent[1])
                parents = self._full_prefixes(ctx, parent, pobj, depth + 1) if pobj else [("", False)]
            else:
                parents = [("", False)]
            for pprefix, pdyn in parents:
                out.append((routes.join(pprefix, mprefix or "", own), pdyn or mdyn or obj.dynamic))
        # de-duplicate, keep order
        seen: set[tuple[str, bool]] = set()
        return [p for p in out if not (p in seen or seen.add(p))]

    # -- endpoints -----------------------------------------------------------------------------------------

    def _route(self, verb: str, call: pyast.Call) -> list[tuple[str, str]]:
        """[(METHOD, path)] for one decorator call, or [] if it is not a route."""
        raise NotImplementedError

    def _candidate_files(self, ctx: FrameworkCtx) -> list[str]:
        out = []
        for fp in ctx.files("python"):
            src = ctx.source(fp)
            if src is not None and any(m in src for m in self.markers):
                out.append(fp)
        return out

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        idx = py_index(ctx)
        for fp in self._candidate_files(ctx):
            root = idx.tree(fp)
            if root is None:
                continue
            imports_pkg: bool | None = None
            for d in pyast.iter_definitions(root, functions=True):
                if d.kind != "function" or not d.decorators:
                    continue
                for dec in d.decorators:
                    name, call = pyast.decorator_call(dec)
                    if call is None or name is None or "." not in name:
                        continue
                    recv, verb = name.rsplit(".", 1)
                    routes_ = self._route(verb, call)
                    if not routes_:
                        continue
                    found = self._object_for(ctx, fp, recv)
                    if found is None:
                        if imports_pkg is None:
                            imports_pkg = bool(idx.imported_roots(fp) & self.packages)
                        if not imports_pkg and recv not in self.legacy_names:
                            continue
                        if not imports_pkg and self._claimed_elsewhere(ctx, fp, recv):
                            continue
                        key, obj = (fp, recv), RouterObj("router", "?", "")
                    else:
                        key, obj = found
                    handler = ctx.symbol(fp, d.local)
                    for prefix, dynamic in self._full_prefixes(ctx, key, obj):
                        for method, raw in routes_:
                            full = routes.join(prefix, raw) if prefix else (raw if raw.startswith("/") else "/" + raw)
                            yield EndpointHit(
                                method=method,
                                path=routes.canonical(full, self.path_style),
                                handler_id=handler.id if handler else None,
                                file_path=fp,
                                line=dec.start_point[0] + 1,
                                framework=self.id,
                                metadata={
                                    "raw_path": full,
                                    "router": recv,
                                    **({"prefix_dynamic": True} if dynamic else {}),
                                    **self._extra_meta(call),
                                },
                            )

    def _claimed_elsewhere(self, ctx: FrameworkCtx, fp: str, recv: str) -> bool:
        return False

    def _extra_meta(self, call: pyast.Call) -> dict:
        return {}


def _nested_assignments(root) -> list[tuple[str, object]]:
    """``name = value`` inside function bodies (any depth), in source order."""
    out = []
    for fn in pyast.walk(root, {"function_definition"}):
        body = fn.child_by_field_name("body")
        if body is None:
            continue
        for node in pyast.walk(body, {"assignment"}):
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if left is not None and left.type == "identifier" and right is not None:
                out.append((pyast.txt(left), right))
    return out


class FastAPIPlugin(_RouterFramework):
    id = "fastapi"
    display_name = "FastAPI"
    ctors: Mapping[str, str] = {"FastAPI": "app", "APIRouter": "router"}
    prefix_kw = "prefix"
    mount_call = "include_router"
    mount_prefix_kw = "prefix"
    packages = frozenset({"fastapi"})
    markers = (b"fastapi", b"APIRouter", b"FastAPI", b"@router.", b"@app.")
    legacy_names = frozenset({"router", "app"})
    alive_decorators = (
        ("alive_framework", r"@router\.(get|post|put|delete|patch)"),
        ("alive_framework", r"@app\.(get|post|put|delete|patch)"),
        ("alive_framework", r"@\w+\.(api_route|websocket|websocket_route)\s*\("),
        ("alive_framework", r"@\w+\.(exception_handler|middleware)\s*\("),
    )

    def _route(self, verb: str, call: pyast.Call) -> list[tuple[str, str]]:
        if verb in _HTTP:
            path = pyast.string_value(call.arg(0, "path"))
            return [(verb.upper(), path)] if path is not None else []
        if verb == "api_route":
            path = pyast.string_value(call.arg(0, "path"))
            methods = pyast.string_list(call.kwargs.get("methods")) or ["GET"]
            return [(m.upper(), path) for m in methods] if path is not None else []
        if verb in ("websocket", "websocket_route"):
            path = pyast.string_value(call.arg(0, "path"))
            return [("WS", path)] if path is not None else []
        return []

    def _claimed_elsewhere(self, ctx: FrameworkCtx, fp: str, recv: str) -> bool:
        # A legacy-named receiver (``app``) in a file that builds a Flask app belongs to Flask
        return py_index(ctx).imports_any(fp, frozenset({"flask", "quart"}))

    def _extra_meta(self, call: pyast.Call) -> dict:
        rm = call.kwargs.get("response_model")
        return {"response_model": pyast.txt(rm).strip("\"'")} if rm is not None else {}


class FlaskPlugin(_RouterFramework):
    id = "flask"
    display_name = "Flask"
    ctors: Mapping[str, str] = {"Flask": "app", "Blueprint": "router", "Quart": "app"}
    prefix_kw = "url_prefix"
    mount_call = "register_blueprint"
    mount_prefix_kw = "url_prefix"
    mount_overrides_prefix = True
    packages = frozenset({"flask", "quart"})
    markers = (b"flask", b"Flask", b"Blueprint", b"quart")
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

    def _route(self, verb: str, call: pyast.Call) -> list[tuple[str, str]]:
        path = pyast.string_value(call.arg(0, "rule"))
        if path is None:
            return []
        if verb == "route":
            methods = pyast.string_list(call.kwargs.get("methods")) or ["GET"]
            return [(m.upper(), path) for m in methods]
        if verb in ("get", "post", "put", "delete", "patch"):
            return [(verb.upper(), path)]
        return []

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        yield from super().endpoints(ctx)
        yield from self._url_rules(ctx)

    def _url_rules(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        """``app.add_url_rule("/orders", view_func=OrderView.as_view("orders"))``."""
        idx = py_index(ctx)
        for fp in self._candidate_files(ctx):
            src = ctx.source(fp)
            if src is None or b"add_url_rule" not in src:
                continue
            root = idx.tree(fp)
            if root is None:
                continue
            for node in pyast.walk(root, {"call"}):
                call = pyast.as_call(node)
                if call is None or call.func is None or not call.func.endswith(".add_url_rule"):
                    continue
                rule = pyast.string_value(call.arg(0, "rule"))
                view = call.arg(2, "view_func")
                if rule is None or view is None:
                    continue
                vcall = pyast.as_call(view)
                ref = (vcall.func.rsplit(".", 1)[0] if vcall and vcall.func and vcall.func.endswith(".as_view")
                       else pyast.dotted(view))
                handler = idx.handler(fp, ref) if ref else None
                recv = call.func.rsplit(".", 1)[0]
                found = self._object_for(ctx, fp, recv)
                prefixes = self._full_prefixes(ctx, *found) if found else [("", False)]
                methods = pyast.string_list(call.kwargs.get("methods"))
                if methods is None and handler is not None and handler.kind.value == "Class":
                    # MethodView collects the verbs its in-repo bases define too
                    methods = [name.upper() for name in idx.inherited_members(handler) if name in _HTTP] or ["ANY"]
                for prefix, dynamic in prefixes:
                    full = routes.join(prefix, rule)
                    for method in methods or ["GET"]:
                        yield EndpointHit(
                            method=method.upper(), path=routes.canonical(full, "angle"),
                            handler_id=handler.id if handler else None, file_path=fp,
                            line=node.start_point[0] + 1, framework=self.id,
                            metadata={"raw_path": full, "router": recv, **({"prefix_dynamic": True} if dynamic else {})},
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

