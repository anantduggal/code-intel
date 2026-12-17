"""Django (and Django REST framework): URLconfs, class-based views, routers, and what Django calls by convention.

Endpoints come from ``urlpatterns`` (``path`` / ``re_path`` / ``url``), with ``include()`` prefixes composed across
URLconf modules and DRF router registrations expanded to their list/detail routes. A function view takes every
method ("ANY") unless ``@require_http_methods`` / ``@require_GET`` / ``@api_view`` say otherwise; a class-based view
takes the HTTP methods it defines.

Alive roots: models, admin, forms, serializers, views, management commands, migrations, app configs, template
tags, and anything named by a dotted path string in a settings module (MIDDLEWARE, backends, Celery tasks, ...).
"""

from __future__ import annotations

import re
from collections import defaultdict, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from code_intel.constants import NodeKind
from pipeline.frameworks import pyast, routes
from pipeline.frameworks.base import AliveBase, BaseFrameworkPlugin, EndpointHit
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pyindex import py_index

_HTTP = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
_ROUTE_FUNCS = {"path": "angle", "re_path": "regex", "url": "regex"}
_DOTTED = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)+$")
# Mount points kept per URLconf. Real projects mount a URLconf once or twice (the three eval apps: at most 2), but
# include() can form cycles: Django 5.1.4's tests/urlpatterns_reverse URLconfs include each other, and unbounded
# expansion gave one URLconf 2,593 prefixes, 43,526 routes in all, and a process-detection stall. With 8: 947.
_MAX_PREFIXES = 8
_ROOT_URLCONF = re.compile(rb"""\bROOT_URLCONF\s*=\s*["']([A-Za-z_][\w.]*)["']""")

# DRF viewset actions -> (method, detail route?)
_VIEWSET_ACTIONS = {
    "list": ("GET", False),
    "create": ("POST", False),
    "retrieve": ("GET", True),
    "update": ("PUT", True),
    "partial_update": ("PATCH", True),
    "destroy": ("DELETE", True),
}
_VIEWSET_BASE_ACTIONS = {
    "ModelViewSet": ("list", "create", "retrieve", "update", "partial_update", "destroy"),
    "ReadOnlyModelViewSet": ("list", "retrieve"),
}
_METHOD_DECORATORS = {
    "require_GET": ["GET"],
    "require_POST": ["POST"],
    "require_safe": ["GET", "HEAD"],
}

_VIEW_BASES = (
    "View", "TemplateView", "RedirectView", "ListView", "DetailView", "CreateView", "UpdateView", "DeleteView",
    "FormView", "ArchiveIndexView", "YearArchiveView", "MonthArchiveView", "DayArchiveView", "DateDetailView",
    "LoginView", "LogoutView", "PasswordChangeView", "PasswordResetView",
    "APIView", "GenericAPIView", "ViewSet", "GenericViewSet", "ModelViewSet", "ReadOnlyModelViewSet",
    "ListAPIView", "CreateAPIView", "RetrieveAPIView", "UpdateAPIView", "DestroyAPIView", "ListCreateAPIView",
    "RetrieveUpdateAPIView", "RetrieveDestroyAPIView", "RetrieveUpdateDestroyAPIView",
)


# A route as Django composes it: the include prefixes then the route, each (text, style) piece in its own syntax
# (path() angle brackets, re_path() regex). Django concatenates the pieces as strings, so they are converted one at
# a time and then concatenated (see _paths); one regex style for the whole joined string misread a path() prefix
# in front of a re_path(), and an alternation in an included pattern as spanning its prefix.
Pieces = tuple[tuple[str, str], ...]


@dataclass
class _Entry:
    file: str
    line: int
    route: Pieces  # the route pieces from this file: inline include([...]) prefixes, then the route itself
    view: Any  # the view expression node
    name: str | None = None  # path(..., name="order-detail"), what reverse() looks routes up by


@dataclass
class _UrlConf:
    entries: list[_Entry] = field(default_factory=list)
    includes: list[tuple[Pieces, str]] = field(default_factory=list)  # (route prefix, target file)
    router_includes: list[tuple[Pieces, tuple[str, str]]] = field(default_factory=list)  # (prefix, router)


class DjangoPlugin(BaseFrameworkPlugin):
    id = "django"
    display_name = "Django / Django REST framework"
    languages = frozenset({"python"})
    packages = frozenset({"django", "rest_framework"})
    alive_decorators = (
        ("alive_signal", r"@receiver\b"),
        ("alive_framework", r"@(admin\.)?register\s*\("),
        ("alive_framework", r"@admin\.(action|display)\b"),
        ("alive_framework", r"@register\.(filter|simple_tag|inclusion_tag|tag|assignment_tag)\b"),
        ("alive_framework", r"@action\s*\("),
        ("alive_framework", r"@api_view\b"),
    )
    alive_bases: Mapping[str, AliveBase] = {
        "Model": AliveBase(
            "model",
            frozenset({"__str__", "save", "delete", "clean", "clean_fields", "full_clean", "validate_unique",
                       "get_absolute_url", "natural_key", "from_db", "refresh_from_db", "validate_constraints"}),
            nested=frozenset({"Meta"}),
        ),
        "Manager": AliveBase("model manager", frozenset({"*"})),
        "BaseManager": AliveBase("model manager", frozenset({"*"})),
        "QuerySet": AliveBase("queryset", frozenset({"*"})),
        "ModelAdmin": AliveBase("admin", frozenset({"*"})),
        "TabularInline": AliveBase("admin inline", frozenset({"*"})),
        "StackedInline": AliveBase("admin inline", frozenset({"*"})),
        "AppConfig": AliveBase("app config", frozenset({"ready"})),
        "BaseCommand": AliveBase("management command", frozenset({"handle", "add_arguments", "execute", "check"})),
        "Form": AliveBase("form", frozenset({"clean", "save", "is_valid", "get_initial_for_field"}),
                          prefixes=("clean_",), nested=frozenset({"Meta"})),
        "ModelForm": AliveBase("form", frozenset({"clean", "save"}), prefixes=("clean_",), nested=frozenset({"Meta"})),
        "BaseFormSet": AliveBase("formset", frozenset({"clean"})),
        "Serializer": AliveBase("serializer", frozenset({"validate", "create", "update", "to_representation",
                                                        "to_internal_value", "save"}),
                                prefixes=("validate_", "get_"), nested=frozenset({"Meta"})),
        "ModelSerializer": AliveBase("serializer", frozenset({"validate", "create", "update", "to_representation",
                                                             "to_internal_value", "save"}),
                                     prefixes=("validate_", "get_"), nested=frozenset({"Meta"})),
        "Field": AliveBase("model/form field", frozenset({"from_db_value", "to_python", "get_prep_value",
                                                          "get_db_prep_value", "deconstruct", "db_type", "formfield",
                                                          "contribute_to_class", "value_to_string", "pre_save",
                                                          "validate", "clean", "prepare_value", "widget_attrs"})),
        "BasePermission": AliveBase("permission", frozenset({"has_permission", "has_object_permission"})),
        "BaseAuthentication": AliveBase("authentication", frozenset({"authenticate", "authenticate_header"})),
        "MiddlewareMixin": AliveBase("middleware", frozenset({"*"})),
        "Migration": AliveBase("migration", frozenset({"*"})),
        "Sitemap": AliveBase("sitemap", frozenset({"*"})),
        "Feed": AliveBase("feed", frozenset({"*"})),
        "Node": AliveBase("template node", frozenset({"render"}), keep_class=False),
        "Widget": AliveBase("widget", frozenset({"render", "get_context", "value_from_datadict", "format_value"})),
        "Storage": AliveBase("storage", frozenset({"*"})),
        "ModelBackend": AliveBase("auth backend", frozenset({"authenticate", "get_user", "has_perm"})),
        "BaseBackend": AliveBase("auth backend", frozenset({"authenticate", "get_user", "has_perm"})),
        **{b: AliveBase("view", frozenset({"*"})) for b in _VIEW_BASES},
    }
    alive_files = (
        ("*migrations/[0-9]*.py", "migration module"),
        ("*/management/commands/*.py", "management command module"),
    )

    # -- URLconfs ------------------------------------------------------------------------------------------

    def _urlconfs(self, ctx: FrameworkCtx) -> dict[str, _UrlConf]:
        cached = ctx.__dict__.get("_django_urlconfs")
        if cached is not None:
            return cached
        idx = py_index(ctx)
        out: dict[str, _UrlConf] = {}
        for fp in ctx.files("python", scan_only=False):
            src = ctx.source(fp)
            if src is None or b"urlpatterns" not in src:
                continue
            root = idx.tree(fp)
            if root is None:
                continue
            conf = _UrlConf()
            for value in self._urlpatterns_values(root):
                self._collect(ctx, fp, value, conf, prefix=())
            if conf.entries or conf.includes or conf.router_includes:
                out[fp] = conf
        ctx.__dict__["_django_urlconfs"] = out
        return out

    @staticmethod
    def _urlpatterns_values(root: Any) -> Iterable[Any]:
        for child in root.children:
            stmt = child.named_children[0] if child.type == "expression_statement" and child.named_children else child
            if stmt.type in ("assignment", "augmented_assignment"):
                left = stmt.child_by_field_name("left")
                if left is not None and pyast.txt(left) == "urlpatterns":
                    right = stmt.child_by_field_name("right")
                    if right is not None:
                        yield right
            elif stmt.type == "call":
                call = pyast.as_call(stmt)
                if call and call.func in ("urlpatterns.append", "urlpatterns.extend", "urlpatterns.insert"):
                    yield from call.args

    def _collect(self, ctx: FrameworkCtx, fp: str, value: Any, conf: _UrlConf, prefix: Pieces) -> None:
        idx = py_index(ctx)
        if value.type == "binary_operator":  # [...] + router.urls
            for side in (value.child_by_field_name("left"), value.child_by_field_name("right")):
                if side is not None:
                    self._collect(ctx, fp, side, conf, prefix)
            return
        if value.type in ("list", "tuple"):
            for item in value.named_children:
                self._collect(ctx, fp, item, conf, prefix)
            return
        if value.type == "attribute" and pyast.txt(value).endswith(".urls"):
            router = idx.resolve_module_attr(fp, pyast.txt(value).rsplit(".", 1)[0])
            if router is not None:
                conf.router_includes.append((prefix, router))
            return
        call = pyast.as_call(value)
        if call is None or call.func is None:
            return
        fname = call.func.rsplit(".", 1)[-1]
        if fname not in _ROUTE_FUNCS:
            return
        route = pyast.string_value(call.arg(0, "route" if fname == "path" else "regex"))
        view = call.arg(1, "view")
        if route is None or view is None:
            return
        joined = (*prefix, (route, _ROUTE_FUNCS[fname]))
        inc = pyast.as_call(view)
        if inc is not None and inc.func is not None and inc.func.rsplit(".", 1)[-1] == "include":
            target = inc.arg(0, "arg")
            if target is not None and target.type == "tuple" and target.named_children:
                target = target.named_children[0]
            if target is None:
                return
            if target.type in ("list", "tuple"):
                self._collect(ctx, fp, target, conf, joined)
                return
            module = pyast.string_value(target)
            if module is not None:
                mf = ctx.py_module_file(module, fp)
                if mf is not None:
                    conf.includes.append((joined, mf))
                return
            ref = pyast.dotted(target)
            if ref is None:
                return
            if ref.endswith(".urls"):
                router = idx.resolve_module_attr(fp, ref.rsplit(".", 1)[0])
                if router is not None and self._router_regs(ctx).get(router):
                    conf.router_includes.append((joined, router))
                    return
            # include(orders.urls) with ``from orders import urls`` / ``import orders.urls``
            imp = idx.imports(fp).get(ref) or idx.imports(fp).get(ref.split(".", 1)[0])
            module = None
            if imp is not None:
                module = imp.module if imp.attr is None else f"{imp.module}.{imp.attr}"
                if imp.attr is None and ref != imp.module and ref.startswith(imp.module.split(".", 1)[0] + "."):
                    module = ref
            mf = ctx.py_module_file(module, fp) if module else None
            if mf is not None:
                conf.includes.append((joined, mf))
            return
        conf.entries.append(_Entry(fp, call.node.start_point[0] + 1, joined, view, pyast.string_value(call.kwargs.get("name"))))

    def _prefixes(self, ctx: FrameworkCtx) -> dict[str, list[Pieces]]:
        """URLconf file -> the prefixes it is served under; a URLconf nobody includes is a root (prefix ())."""
        confs = self._urlconfs(ctx)
        included: set[str] = set()
        for fp, conf in confs.items():
            included.update(target for _pre, target in conf.includes if target != fp)
        # Breadth-first from the root URLconfs: shortest mount chains first, at most _MAX_PREFIXES per URLconf, so
        # include cycles (a URLconf reachable from itself) stay bounded. Roots are the URLconfs settings name as
        # ROOT_URLCONF (Django serves those at / even when something else includes them) and those nobody includes.
        out: dict[str, list[Pieces]] = {fp: [] for fp in confs}
        named = self._root_urlconfs(ctx, confs)
        roots = [fp for fp in confs if fp in named or fp not in included]
        queue: deque[tuple[str, Pieces]] = deque((fp, ()) for fp in roots)
        for fp in roots:
            out[fp].append(())
        while True:
            while queue:
                fp, pre = queue.popleft()
                for ipre, target in confs[fp].includes:
                    if target not in out or target == fp:
                        continue
                    item = pre + ipre
                    if len(out[target]) < _MAX_PREFIXES and item not in out[target]:
                        out[target].append(item)
                        queue.append((target, item))
            unreached = [fp for fp in confs if not out[fp]]
            if not unreached:
                break
            # A cycle that no root reaches and no settings name. Serve one member at /, preferring the likeliest
            # project URLconf: a urls.py, then the shallowest path (alphabetical order picked a nested include).
            entry = min(unreached, key=lambda f: (PurePosixPath(f).name != "urls.py", f.count("/"), f))
            out[entry].append(())
            queue.append((entry, ()))
        return out

    def _root_urlconfs(self, ctx: FrameworkCtx, confs: dict[str, _UrlConf]) -> set[str]:
        """URLconf files named by ``ROOT_URLCONF = "pkg.urls"`` anywhere in the repo (settings modules vary)."""
        out: set[str] = set()
        for fp in ctx.files("python", scan_only=False):
            src = ctx.source(fp)
            if src is None or b"ROOT_URLCONF" not in src:
                continue
            for m in _ROOT_URLCONF.finditer(src):
                target = ctx.py_module_file(m.group(1).decode(), near=fp)
                if target in confs:
                    out.add(target)
        return out

    # -- DRF routers ---------------------------------------------------------------------------------------

    def _router_regs(self, ctx: FrameworkCtx) -> dict[tuple[str, str], list[tuple[str, Any, str, int]]]:
        """(file, router var) -> [(prefix, viewset node, file, line)] from ``router.register(...)``."""
        cached = ctx.__dict__.get("_django_routers")
        if cached is not None:
            return cached
        idx = py_index(ctx)
        out: dict[tuple[str, str], list] = defaultdict(list)
        for fp in ctx.files("python", scan_only=False):
            src = ctx.source(fp)
            if src is None or b".register(" not in src or b"Router" not in src:
                continue
            root = idx.tree(fp)
            if root is None:
                continue
            routers = {name: c.func.rsplit(".", 1)[-1] for name, value, _ in pyast.module_assignments(root)
                       if (c := pyast.as_call(value)) and c.func and c.func.rsplit(".", 1)[-1].endswith("Router")}
            kinds = ctx.__dict__.setdefault("_django_router_kinds", {})
            for name, ctor in routers.items():
                kinds[(fp, name)] = ctor
            for node in pyast.walk(root, {"call"}):
                call = pyast.as_call(node)
                if call is None or call.func is None or not call.func.endswith(".register"):
                    continue
                recv = call.func.rsplit(".", 1)[0]
                if recv not in routers:
                    continue
                prefix = pyast.string_value(call.arg(0, "prefix"))
                ref = pyast.dotted(call.arg(1, "viewset"))
                if prefix is None or ref is None:
                    continue
                vs = idx.handler(fp, ref)
                out[(fp, recv)].append((prefix, vs, fp, node.start_point[0] + 1))
        ctx.__dict__["_django_routers"] = out
        return out

    def _viewset_hits(self, ctx, prefix: Pieces, reg, conf_file: str) -> Iterable[EndpointHit]:
        rprefix, vs, reg_file, line = reg
        # DRF formats the registered prefix (and an @action's url_path) into a regex: "^{prefix}/{lookup}/$".
        base = (*prefix, (rprefix.strip("^").rstrip("$").strip("/"), "regex"))
        if vs is None:
            return
        members = py_index(ctx).inherited_members(vs)
        actions = {a for a in _VIEWSET_ACTIONS if a in members}
        anc = ctx.ancestry(vs)
        for b, acts in _VIEWSET_BASE_ACTIONS.items():
            if b in anc:
                actions |= set(acts)
        for act in sorted(actions, key=list(_VIEWSET_ACTIONS).index):
            method, detail = _VIEWSET_ACTIONS[act]
            pieces = (*base, ("/{pk}/" if detail else "/", "brace"))
            target = members.get(act) or vs
            paths, meta = _paths(pieces)
            for path in paths:
                yield EndpointHit(method, path, target.id, reg_file, line, self.id,
                                  {"raw_path": _raw(pieces), "view": vs.name, "action": act, "router": "drf", **meta})
        # @action(detail=..., methods=[...], url_path=...)
        root = py_index(ctx).tree(vs.file_path)
        if root is None:
            return
        for d in pyast.iter_definitions(root):
            if d.kind != "function" or d.parent_class != _local(vs):
                continue
            for dec in d.decorators:
                name, call = pyast.decorator_call(dec)
                if name != "action" or call is None:
                    continue
                detail = pyast.txt(call.kwargs.get("detail")) == "True"
                methods = pyast.string_list(call.kwargs.get("methods")) or ["get"]
                url_path = pyast.string_value(call.kwargs.get("url_path")) or d.name
                pieces = (*base, ("/{pk}/" if detail else "/", "brace"), (url_path, "regex"), ("/", "brace"))
                target = ctx.symbol(vs.file_path, d.local)
                paths, meta = _paths(pieces)
                for m in methods:
                    for path in paths:
                        yield EndpointHit(m.upper(), path, target.id if target else vs.id, vs.file_path,
                                          dec.start_point[0] + 1, self.id,
                                          {"raw_path": _raw(pieces), "view": vs.name, "action": d.name,
                                           "router": "drf", **meta})

    # -- endpoints -----------------------------------------------------------------------------------------

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        confs = self._urlconfs(ctx)
        if not confs:
            return
        prefixes = self._prefixes(ctx)
        regs = self._router_regs(ctx)
        for fp, conf in confs.items():
            if ctx.scan_files is not None and fp not in ctx.scan_files:
                continue
            namespace = _app_name(ctx, fp)
            for pre in prefixes.get(fp, [()]):
                for e in conf.entries:
                    pieces = pre + e.route
                    paths, meta = _paths(pieces)
                    info = {"raw_path": "/" + _raw(pieces).lstrip("^/"), "view": pyast.txt(e.view)[:120], **meta,
                            **_url_name(e.name, namespace)}
                    for method, handler in self._view_methods(ctx, fp, e.view):
                        for path in paths:
                            yield EndpointHit(method, path, handler.id if handler else None, fp, e.line, self.id,
                                              dict(info))
                for rpre, router in conf.router_includes:
                    base = pre + rpre
                    if ctx.__dict__.get("_django_router_kinds", {}).get(router) == "DefaultRouter":
                        root_paths, meta = _paths((*base, ("/", "brace")))
                        for path in root_paths:
                            yield EndpointHit("GET", path, None, router[0], 1, self.id,
                                              {"raw_path": _raw(base) or "/", "view": "api-root", "router": "drf",
                                               **meta})
                    for reg in regs.get(router, ()):
                        yield from self._viewset_hits(ctx, base, reg, fp)

    def _view_methods(self, ctx: FrameworkCtx, fp: str, view: Any) -> list[tuple[str, Any]]:
        idx = py_index(ctx)
        call = pyast.as_call(view)
        if call is not None and call.func is not None and call.func.endswith(".as_view"):
            ref = call.func.rsplit(".", 1)[0]
            cls = idx.handler(fp, ref)
            if cls is None:
                return [(_generic_view_method(ref.rsplit(".", 1)[-1]), None)]
            # A view serves the verbs it defines or inherits from an in-repo base ("class OrderView(ShopView)" with
            # get() on ShopView serves GET). Django's own View defines options() for every view, so an inherited
            # options() says nothing about this one; outside Django's repo View is not in the repo and never shows.
            members = idx.inherited_members(cls)
            own = {m.name.rsplit(".", 1)[-1] for m in ctx.members(cls)}
            hits = [(verb.upper(), members[verb]) for verb in _HTTP
                    if verb in members and (verb != "options" or verb in own)]
            # DRF ViewSet.as_view({"get": "list", "post": "create"})
            if not hits and call.args and call.args[0].type == "dictionary":
                for pair in call.args[0].named_children:
                    k = pyast.string_value(pair.child_by_field_name("key"))
                    v = pyast.string_value(pair.child_by_field_name("value"))
                    if k and v:
                        hits.append((k.upper(), members.get(v) or cls))
            if not hits:
                hits = [(_generic_view_method_for(ctx, cls), cls)]
            return hits
        ref = pyast.dotted(view)
        if ref is None:
            return []
        fn = idx.handler(fp, ref)
        if fn is None:
            return [("ANY", None)]
        if fn.kind == NodeKind.CLASS:
            return [("ANY", fn)]
        return [(m, fn) for m in _decorated_methods(fn)]

    # -- alive ---------------------------------------------------------------------------------------------

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots = super().alive(ctx)
        idx = py_index(ctx)
        for fp in ctx.files("python", scan_only=False):
            base = fp.rsplit("/", 1)[-1]
            if not ("settings" in base or "/settings/" in fp or base in ("celeryconfig.py", "celery.py")):
                continue
            root = idx.tree(fp)
            if root is None:
                continue
            for s in pyast.walk(root, {"string"}):
                value = pyast.string_value(s)
                if value is None or not _DOTTED.match(value):
                    continue
                node = idx.resolve_absolute(value, fp)
                if node is not None:
                    roots.setdefault(node.id, f"alive_framework: django: named in settings ({value})")
                    if node.kind == NodeKind.CLASS:
                        for m in ctx.members(node):
                            if not m.name.rsplit(".", 1)[-1].startswith("_") or m.name.endswith("__"):
                                roots.setdefault(m.id, f"alive_framework: django: method of {value} (named in settings)")
        return roots


def _app_name(ctx: FrameworkCtx, fp: str) -> str | None:
    """A URLconf's ``app_name``, the namespace ``reverse("orders:detail")`` names its routes under."""
    root = py_index(ctx).tree(fp)
    found = [v for n, v, _ in pyast.module_assignments(root) if n == "app_name"] if root is not None else []
    return pyast.string_value(found[-1]) if found else None


def _url_name(name: str | None, namespace: str | None) -> dict[str, str]:
    """The ``url_name`` (and ``url_namespace``) an Endpoint carries for a route with ``name=``."""
    if name is None:
        return {}
    return {"url_name": name, **({"url_namespace": namespace} if namespace else {})}


def _concat(prefix: str, route: str) -> str:
    """An include prefix followed by a route; a regex route's ``^`` anchor and a prefix's ``$`` go."""
    if not prefix:
        return route
    return prefix.rstrip("$") + route.lstrip("^")


def _raw(pieces: Pieces) -> str:
    """The route as written, pieces concatenated: the Endpoint's ``raw_path``."""
    out = ""
    for text, _style in pieces:
        out = _concat(out, text)
    return out


def _paths(pieces: Pieces) -> tuple[list[str], dict[str, Any]]:
    """Canonical paths a route serves, primary first, and metadata to record on each of its Endpoints.

    Pieces are converted one at a time and concatenated as Django does. A regex piece can serve several shapes
    (``routes.regex_forms``); their combinations are capped at ``routes.FORMS_LIMIT`` and shapes that differ only
    in parameter names or a trailing slash count once. A regex Python cannot read keeps the textual rewrite and is
    marked ``regex: "unparsed"`` (Django itself rejects it at startup, so it is not served).
    """
    forms = [""]
    meta: dict[str, Any] = {}
    for text, style in pieces:
        alts = routes.regex_forms(text) if style == "regex" else None
        if alts is None:
            if style == "regex":
                meta["regex"] = "unparsed"
            alts = [routes.fragment(text, style)]
        forms = [a + b for a in forms for b in alts][: routes.FORMS_LIMIT]
    out: list[str] = []
    seen: set[str] = set()
    for form in forms:
        path = routes.finish(form)
        key = routes.match_key(path)
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out, meta


def _local(node) -> str:
    from pipeline.frameworks.context import local_name

    return local_name(node)


def _decorated_methods(fn) -> list[str]:
    for dec in fn.decorators or ():
        text = dec.lstrip("@")
        name = text.split("(", 1)[0].strip().rsplit(".", 1)[-1]
        if name in _METHOD_DECORATORS:
            return _METHOD_DECORATORS[name]
        if name in ("require_http_methods", "api_view"):
            found = re.findall(r"[\"']([A-Za-z]+)[\"']", text)
            if found:
                return [m.upper() for m in found]
            if name == "api_view":
                return ["GET"]
    return ["ANY"]


def _generic_view_method(name: str) -> str:
    if name in ("TemplateView", "ListView", "DetailView", "ArchiveIndexView", "RedirectView"):
        return "GET" if name != "RedirectView" else "ANY"
    return "ANY"


def _generic_view_method_for(ctx: FrameworkCtx, cls) -> str:
    anc = ctx.ancestry(cls)
    if anc & {"TemplateView", "ListView", "DetailView", "ArchiveIndexView", "ListAPIView", "RetrieveAPIView"}:
        return "GET"
    return "ANY"
