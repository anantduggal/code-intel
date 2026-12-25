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
from dataclasses import dataclass, field, replace
from pathlib import PurePosixPath
from typing import Any

from code_intel.constants import NodeKind
from pipeline.frameworks import pynotes, routes
from pipeline.frameworks.base import AliveBase, BaseFrameworkPlugin, EndpointHit, Ways
from pipeline.frameworks.context import FrameworkCtx
from pipeline.frameworks.pyindex import py_index

_HTTP = ("get", "post", "put", "patch", "delete", "head", "options", "trace")
# Mount points kept per URLconf. Real projects mount a URLconf once or twice (the three eval apps: at most 2), but
# include() can form cycles: Django 5.1.4's tests/urlpatterns_reverse URLconfs include each other, and unbounded
# expansion gave one URLconf 2,593 prefixes, 43,526 routes in all, and a process-detection stall. With 8: 947.
_MAX_PREFIXES = 8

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
    view: dict[str, Any]  # what is written there (``pynotes._view``)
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
        for fp in ctx.files("python"):
            conf = _UrlConf()
            for url in idx.web(fp, self.id).get("urls", ()):
                self._collect(ctx, fp, url, conf)
            if conf.entries or conf.includes or conf.router_includes:
                out[fp] = conf
        ctx.__dict__["_django_urlconfs"] = out
        return out

    def _collect(self, ctx: FrameworkCtx, fp: str, url: list[Any], conf: _UrlConf) -> None:
        """One thing that the ``urlpatterns`` of a file serve, as ``pynotes._url`` notes it."""
        idx, kind = py_index(ctx), url[0]
        pieces: Pieces = tuple((text, style) for text, style in url[1])
        if kind == "view":
            _view, _pieces, line, view, name = url
            conf.entries.append(_Entry(fp, line, pieces, view, name))
            return
        ref = url[2]
        if kind == "router":
            router = idx.resolve_module_attr(fp, ref)
            if router is not None:
                conf.router_includes.append((pieces, router))
            return
        module: str | None = ref
        if kind == "named":
            if ref.endswith(".urls"):
                router = idx.resolve_module_attr(fp, ref.rsplit(".", 1)[0])
                if router is not None and self._router_regs(ctx).get(router):
                    conf.router_includes.append((pieces, router))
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
            conf.includes.append((pieces, mf))

    def _prefixes(self, ctx: FrameworkCtx) -> dict[str, dict[Pieces, tuple[str, ...]]]:
        """URLconf file -> the prefixes it is served under, each with the files of the tests that alone serve it there; a URLconf nobody
        includes is a root (prefix ()). A root of a test (``tests/urls.py``) serves tests alone, with all that it includes."""
        confs = self._urlconfs(ctx)
        included: set[str] = set()
        for fp, conf in confs.items():
            included.update(target for _pre, target in conf.includes if target != fp)
        # Breadth-first from the root URLconfs: the application's before those of tests, shortest mount chains first, at most
        # _MAX_PREFIXES per URLconf, so include cycles (a URLconf reachable from itself) stay bounded. Roots are the URLconfs settings
        # name as ROOT_URLCONF (Django serves those at / even when something else includes them) and those nobody includes.
        out: dict[str, Ways[Pieces]] = {fp: Ways() for fp in confs}
        named = self._root_urlconfs(ctx, confs)
        roots = [fp for fp in confs if fp in named or fp not in included]
        queue: deque[tuple[str, Pieces, str]] = deque()
        of_tests: deque[tuple[str, Pieces, str]] = deque()
        while True:
            for fp in roots:
                test = "" if fp in named else ctx.test(fp)
                (of_tests if test else queue).append((fp, (), test))
            while queue or of_tests:
                fp, pre, test = (queue or of_tests).popleft()
                if not out[fp].add(pre, test, _MAX_PREFIXES):
                    continue
                for ipre, target in confs[fp].includes:
                    if target in out and target != fp:
                        (of_tests if test else queue).append((target, pre + ipre, test))
            # A cycle that no root reaches and no settings name. Serve one member at /, preferring the likeliest
            # project URLconf: a urls.py, then the shallowest path (alphabetical order picked a nested include).
            unreached = [fp for fp in confs if not out[fp].places()]
            if not unreached:
                return {fp: ways.places() for fp, ways in out.items()}
            roots = [min(unreached, key=lambda f: (PurePosixPath(f).name != "urls.py", f.count("/"), f))]

    def _root_urlconfs(self, ctx: FrameworkCtx, confs: dict[str, _UrlConf]) -> set[str]:
        """URLconf files that settings of the application name, ``ROOT_URLCONF = "pkg.urls"`` anywhere in the repo (settings modules vary)."""
        settings = (fp for fp in ctx.files("python") if not ctx.test(fp))
        named = ((fp, module) for fp in settings for module in py_index(ctx).web(fp, self.id).get("roots", ()))
        return {target for fp, module in named if (target := ctx.py_module_file(module, near=fp)) in confs}

    # -- DRF routers ---------------------------------------------------------------------------------------

    def _router_regs(self, ctx: FrameworkCtx) -> dict[tuple[str, str], list[tuple[str, Any, str, int]]]:
        """(file, router var) -> [(prefix, viewset node, file, line)] from ``router.register(...)``."""
        cached = ctx.__dict__.get("_django_routers")
        if cached is not None:
            return cached
        idx = py_index(ctx)
        out: dict[tuple[str, str], list] = defaultdict(list)
        kinds = ctx.__dict__.setdefault("_django_router_kinds", {})
        for fp in ctx.files("python"):
            found = idx.web(fp, self.id)
            kinds |= {(fp, name): made_by for name, made_by in found.get("routers", {}).items()}
            for router, prefix, view_set, line in found.get("registered", ()):
                out[(fp, router)].append((prefix, idx.handler(fp, view_set), fp, line))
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
        for name, local, dec_line, detail, methods, url_path in ctx.note(vs.file_path, pynotes.view_actions).get(_local(vs), ()):
            pieces = (*base, ("/{pk}/" if detail else "/", "brace"), (url_path, "regex"), ("/", "brace"))
            target = ctx.symbol(vs.file_path, local)
            paths, meta = _paths(pieces)
            for m in methods:
                for path in paths:
                    yield EndpointHit(m.upper(), path, target.id if target else vs.id, vs.file_path, dec_line, self.id,
                                      {"raw_path": _raw(pieces), "view": vs.name, "action": name, "router": "drf", **meta})

    # -- endpoints -----------------------------------------------------------------------------------------

    def endpoints(self, ctx: FrameworkCtx) -> Iterable[EndpointHit]:
        confs = self._urlconfs(ctx)
        if not confs:
            return
        prefixes = self._prefixes(ctx)
        regs = self._router_regs(ctx)
        for fp, conf in confs.items():
            namespace = py_index(ctx).web(fp, self.id).get("app_name")
            for pre, tests in prefixes[fp].items():
                for e in conf.entries:
                    pieces = pre + e.route
                    paths, meta = _paths(pieces)
                    info = {"raw_path": "/" + _raw(pieces).lstrip("^/"), "view": e.view["text"], **meta,
                            **_url_name(e.name, namespace)}
                    for method, handler in self._view_methods(ctx, fp, e.view):
                        for path in paths:
                            yield EndpointHit(method, path, handler.id if handler else None, fp, e.line, self.id,
                                              dict(info), tests=tests)
                for rpre, router in conf.router_includes:
                    base = pre + rpre
                    if ctx.__dict__.get("_django_router_kinds", {}).get(router) == "DefaultRouter":
                        root_paths, meta = _paths((*base, ("/", "brace")))
                        for path in root_paths:
                            yield EndpointHit("GET", path, None, router[0], 1, self.id,
                                              {"raw_path": _raw(base) or "/", "view": "api-root", "router": "drf",
                                               **meta}, tests=tests)
                    for reg in regs.get(router, ()):
                        for hit in self._viewset_hits(ctx, base, reg, fp):
                            yield replace(hit, tests=tests)

    def _view_methods(self, ctx: FrameworkCtx, fp: str, view: dict[str, Any]) -> list[tuple[str, Any]]:
        idx, ref = py_index(ctx), view.get("of_class")
        if ref is not None:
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
            if not hits:
                hits = [(verb.upper(), members.get(action) or cls) for verb, action in view.get("actions", ())]
            if not hits:
                hits = [(_generic_view_method_for(ctx, cls), cls)]
            return hits
        if "ref" not in view:
            return []
        fn = idx.handler(fp, view["ref"])
        if fn is None:
            return [("ANY", None)]
        if fn.kind == NodeKind.CLASS:
            return [("ANY", fn)]
        return [(m, fn) for m in _decorated_methods(fn)]

    # -- alive ---------------------------------------------------------------------------------------------

    def alive(self, ctx: FrameworkCtx) -> dict[str, str]:
        roots = super().alive(ctx)
        idx = py_index(ctx)
        for fp in ctx.files("python"):
            for value in idx.web(fp, self.id).get("named", ()):
                node = idx.resolve_absolute(value, fp)
                if node is not None:
                    roots.setdefault(node.id, f"alive_framework: django: named in settings ({value})")
                    if node.kind == NodeKind.CLASS:
                        for m in ctx.members(node):
                            if not m.name.rsplit(".", 1)[-1].startswith("_") or m.name.endswith("__"):
                                roots.setdefault(m.id, f"alive_framework: django: method of {value} (named in settings)")
        return roots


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
