"""What one Python file says to the framework stage, as plain data: its routes, mounts, requests and constants.

The stage looks at every file in an update too, since a prefix that one file gives moves the routes of another. But what a file itself says
changes with that file alone. So a reader of this module reads it once, and :meth:`FrameworkCtx.note` keeps what it found with the File
node until the file changes.

**A reader gets one file and nothing else**: its path, its text and its tree (:class:`PyFile`). What needs another file, a setting or the
graph, such as what a name stands for, is left to the finders, which get these notes and no tree. ``test_frameworks_notes.py`` reads every
file alone and in its project and wants the same note.

Expressions are noted as :func:`said` gives them, a name as it is written. What a note holds has to come back from JSON as it was: lists,
no tuples, and mappings by text.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from functools import cached_property
from typing import Any

from pipeline.dead_code import is_test_path
from pipeline.frameworks import pyast

#: ``["text", s]``, ``["format", [s or Said, ...]]`` (an f-string), ``["+", Said, Said]``, ``["name", "a.b"]``, for a plain name also what the
#: function gave it before, or ``["call", "a.b" or None, whether it has arguments]``; None for what no finder can read.
Said = list[Any] | None

_DEPTH = 4  # how deep PyIndex.const_str looks into an expression
PATH_DEPTH = 3  # and how many names and sums a request's path is followed through


class PyFile:
    """All that a reader gets."""

    def __init__(self, path: str, source: bytes, parse: Callable[[], Any | None]) -> None:
        self.path, self.source, self._parse = path, source, parse

    @cached_property
    def root(self) -> Any | None:
        return self._parse()

    def has(self, *words: bytes) -> bool:
        """Whether the text has one of these words and can be parsed: asked before the file is parsed."""
        return any(word in self.source for word in words) and self.root is not None

    def calls(self) -> Iterator[tuple[Any, pyast.Call]]:
        """Each call with the name of what is called, one before those it holds."""
        for node in pyast.walk(self.root, frozenset({"call"})):
            call = pyast.as_call(node)
            if call is not None and call.func is not None:
                yield node, call


def _line(node: Any) -> int:
    return node.start_point[0] + 1


def said(node: Any, depth: int = _DEPTH) -> Said:
    """An expression as far as a finder can work out what it is."""
    if node is None or depth < 0:
        return None
    if node.type in ("string", "concatenated_string"):
        plain = pyast.string_value(node)
        if plain is not None:
            return ["text", plain]
        return (
            ["format", [_piece(c, depth) for c in node.children if c.type in ("string_content", "interpolation")]]
            if node.type == "string"
            else None
        )
    if node.type == "binary_operator" and pyast.txt(node.child_by_field_name("operator")) == "+":
        return ["+", *(said(node.child_by_field_name(side), depth - 1) for side in ("left", "right"))]
    if node.type in ("identifier", "attribute"):
        ref = pyast.dotted(node)
        return ["name", ref] if ref is not None else None
    call = pyast.as_call(node)
    return ["call", call.func, bool(call.args)] if call is not None else None


def _piece(child: Any, depth: int) -> str | Said:
    if child.type == "string_content":
        return pyast.txt(child)
    return said(next((c for c in child.named_children if c.type not in ("format_specifier", "type_conversion")), None), depth - 1)


# -- constants, asked of the files that a name leads to ---------------------------------------------------------


def values(file: PyFile) -> dict[str, Said]:
    """What each module-level ``NAME = value`` / ``NAME: T = value`` gives its name; the last one counts."""
    return {name: said(value) for name, value, _ in pyast.module_assignments(file.root)} if file.root is not None else {}


def class_values(file: PyFile) -> dict[str, dict[str, Said]]:
    """The same of each class body, by the class's local name."""
    out: dict[str, dict[str, Said]] = {}
    for d in pyast.iter_definitions(file.root) if file.root is not None else ():
        body = d.node.child_by_field_name("body") if d.kind == "class" else None
        if body is not None and d.local not in out:
            out[d.local] = {name: said(value) for name, value, _ in pyast.module_assignments(body)}
    return out


# -- asked of every file -----------------------------------------------------------------------------------------


def web(file: PyFile) -> dict[str, Any]:
    """What each finder reads of the file, by the finder; nothing for one that finds nothing."""
    return {name: found for name, read in _FINDERS.items() if (found := read(file))}


def _without_empty(**parts: list[Any]) -> dict[str, list[Any]]:
    return {name: found for name, found in parts.items() if found}


_HTTP = ("get", "post", "put", "delete", "patch", "head", "options", "trace")


def _methods(call: pyast.Call) -> list[str] | None:
    return pyast.string_list(call.kwargs.get("methods"))


def _fastapi_route(verb: str, call: pyast.Call) -> list[list[str]]:
    """[[METHOD, path]] for one decorator call, or [] if it is not a route."""
    path = pyast.string_value(call.arg(0, "path"))
    if path is None:
        return []
    if verb in _HTTP:
        return [[verb.upper(), path]]
    if verb == "api_route":
        return [[m.upper(), path] for m in _methods(call) or ["GET"]]
    return [["WS", path]] if verb in ("websocket", "websocket_route") else []


def _flask_route(verb: str, call: pyast.Call) -> list[list[str]]:
    path = pyast.string_value(call.arg(0, "rule"))
    if path is None:
        return []
    if verb == "route":
        return [[m.upper(), path] for m in _methods(call) or ["GET"]]
    return [[verb.upper(), path]] if verb in ("get", "post", "put", "delete", "patch") else []


def _fastapi(file: PyFile) -> dict[str, list[Any]]:
    def model(call: pyast.Call) -> dict[str, str]:
        shape = call.kwargs.get("response_model")
        return {"response_model": pyast.txt(shape).strip("\"'")} if shape is not None else {}

    return _without_empty(
        objects=_routers(file, FASTAPI_OBJECTS, "prefix"),
        mounts=_mounts(file, "include_router", "router", "prefix"),
        routes=_decorated_routes(file, (b"fastapi", b"APIRouter", b"FastAPI", b"@router.", b"@app."), _fastapi_route, model),
    )


def _flask(file: PyFile) -> dict[str, list[Any]]:
    return _without_empty(
        objects=_routers(file, FLASK_OBJECTS, "url_prefix"),
        mounts=_mounts(file, "register_blueprint", "blueprint", "url_prefix"),
        routes=_decorated_routes(file, _FLASK, _flask_route, lambda _call: {}),
        rules=_url_rules(file),
    )


_FLASK = (b"flask", b"Flask", b"Blueprint", b"quart")
FASTAPI_OBJECTS = {"FastAPI": "app", "APIRouter": "router"}  # constructor -> what it makes
FLASK_OBJECTS = {"Flask": "app", "Blueprint": "router", "Quart": "app"}


def _routers(file: PyFile, constructors: dict[str, str], prefix_kw: str) -> list[Any]:
    """[name, constructor, its prefix, whether it is given one] of each name that a constructor's object is given to, a name once: at module
    level first, then in functions (``app = Flask(__name__)`` in ``create_app``)."""
    if not file.has(*map(str.encode, constructors)):
        return []
    out: dict[str, list[Any]] = {}
    for name, value in [*((n, v) for n, v, _ in pyast.module_assignments(file.root)), *_nested_assignments(file.root)]:
        call = pyast.as_call(value)
        made_by = call.func.rsplit(".", 1)[-1] if call is not None and call.func is not None else ""
        if call is not None and made_by in constructors and name not in out:
            prefix = call.kwargs.get(prefix_kw)
            out[name] = [name, made_by, said(prefix), prefix is not None]
    return list(out.values())


def _nested_assignments(root: Any) -> Iterator[tuple[str, Any]]:
    """``name = value`` inside function bodies (any depth), in source order."""
    for fn in pyast.walk(root, {"function_definition"}):
        body = fn.child_by_field_name("body")
        for node in pyast.walk(body, {"assignment"}) if body is not None else ():
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if left is not None and left.type == "identifier" and right is not None:
                yield pyast.txt(left), right


def _mounts(file: PyFile, mount: str, child_kw: str, prefix_kw: str) -> list[Any]:
    """[what it is mounted on, what is mounted, the prefix, whether there is one] of each ``app.include_router(orders.router, prefix="/orders")``."""
    out = []
    for _node, call in file.calls() if file.has(mount.encode()) else ():
        on, dot, name = (call.func or "").rpartition(".")
        child = pyast.dotted(call.arg(0, child_kw))
        if dot and name == mount and child is not None:
            prefix = call.kwargs.get(prefix_kw)
            out.append([on, child, said(prefix), prefix is not None])
    return out


def _decorated_routes(
    file: PyFile,
    markers: tuple[bytes, ...],
    route: Callable[[str, pyast.Call], list[list[str]]],
    more: Callable[[pyast.Call], dict[str, str]],
) -> list[Any]:
    """[receiver, [[METHOD, path]], the function's local name, line, what else its endpoint holds] of each ``@router.get("/x")``."""
    out = []
    for d in pyast.iter_definitions(file.root, functions=True) if file.has(*markers) else ():
        for dec in d.decorators if d.kind == "function" else ():
            name, call = pyast.decorator_call(dec)
            receiver, dot, verb = (name or "").rpartition(".")
            if call is not None and dot and (found := route(verb, call)):
                out.append([receiver, found, d.local, _line(dec), more(call)])
    return out


def _url_rules(file: PyFile) -> list[Any]:
    """[receiver, rule, the view's name, methods or None, line] of each ``app.add_url_rule("/orders", view_func=OrderView.as_view("orders"))``."""
    out = []
    for node, call in file.calls() if b"add_url_rule" in file.source and file.has(*_FLASK) else ():
        receiver, dot, name = (call.func or "").rpartition(".")
        rule, view = pyast.string_value(call.arg(0, "rule")), call.arg(2, "view_func")
        if dot and name == "add_url_rule" and rule is not None and view is not None:
            made = pyast.as_call(view)
            made_by, dot, method = (made.func or "").rpartition(".") if made is not None else ("", "", "")
            out.append([receiver, rule, made_by if dot and method == "as_view" else pyast.dotted(view), _methods(call), _line(node)])
    return out


_ROUTE_OBJECTS = {"Route": "http", "APIRoute": "http", "WebSocketRoute": "ws"}


def _starlette(file: PyFile) -> dict[str, list[Any]]:
    """Of each ``Route(...)``: [kind, path, endpoint, methods or None, where it stands, line]. Of each ``Mount(..., routes=api)``: [the list
    that it names, path, where it stands]."""
    routes, mounts = [], []
    for node, call in file.calls() if file.has(b"Route(", b"Mount(") else ():
        name = (call.func or "").rsplit(".", 1)[-1]
        path = said(call.arg(0, "path"))
        if name in _ROUTE_OBJECTS and path is not None:
            endpoint = pyast.dotted(call.arg(1, "endpoint"))
            routes.append([_ROUTE_OBJECTS[name], path, endpoint, _methods(call), _around(node), _line(node)])
        elif name == "Mount" and (listed := pyast.dotted(call.arg(2, "routes"))) is not None:
            mounts.append([listed, path, _around(node)])
    return _without_empty(routes=routes, mounts=mounts)


def _around(node: Any) -> list[Any]:
    """[the paths of the ``Mount(...)`` calls around a node, innermost first; the module-level list that holds them, or None]."""
    paths: list[Said] = []
    cur = node.parent
    while cur is not None:
        call = pyast.as_call(cur)
        if call is not None and (call.func or "").rsplit(".", 1)[-1] == "Mount":
            paths.append(said(call.arg(0, "path")))
        name = _module_name(cur)
        if name is not None:
            return [paths, name]
        cur = cur.parent
    return [paths, None]


def _module_name(node: Any) -> str | None:
    """The name a module-level ``name = [...]`` assigns, for its assignment node; else None."""
    left = node.child_by_field_name("left") if node.type == "assignment" else None
    stmt = node.parent
    module = stmt.parent if stmt is not None and stmt.type == "expression_statement" else None
    if left is None or left.type != "identifier" or module is None or module.type != "module":
        return None
    return pyast.txt(left)


# -- Django --

DJANGO_ROUTES = {"path": "angle", "re_path": "regex", "url": "regex"}
_DOTTED = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)+$")
_ROOT_URLCONF = re.compile(rb"""\bROOT_URLCONF\s*=\s*["']([A-Za-z_][\w.]*)["']""")


def _django(file: PyFile) -> dict[str, Any]:
    """``urls``: the routes of ``urlpatterns``, in order (:func:`_url`). ``app_name``: the namespace of their names. ``roots``: the modules
    that the file names as ROOT_URLCONF. ``named``: every dotted name that settings hold as a text. ``routers``: name -> constructor of each router of Django REST framework, and ``registered`` with
    them: [router, prefix, view set, line]."""
    out: dict[str, Any] = {}
    if file.has(b"urlpatterns"):
        found = [url for value in _urlpatterns(file.root) for url in _url(value, [])]
        names = [value for name, value, _ in pyast.module_assignments(file.root) if name == "app_name"]
        app_name = pyast.string_value(names[-1]) if names else None
        out |= {"urls": found} if found else {}
        out |= {"app_name": app_name} if app_name is not None else {}
    if roots := [found.decode() for found in _ROOT_URLCONF.findall(file.source)]:
        out["roots"] = roots
    if _holds_settings(file.path) and file.root is not None:
        texts = (pyast.string_value(node) for node in pyast.walk(file.root, {"string"}))
        named = dict.fromkeys(text for text in texts if text is not None and _DOTTED.match(text))
        out |= {"named": list(named)} if named else {}
    if b".register(" in file.source and file.has(b"Router"):
        made = ((name, pyast.as_call(value)) for name, value, _ in pyast.module_assignments(file.root))
        routers = {name: c.func.rsplit(".", 1)[-1] for name, c in made if c is not None and c.func and c.func.endswith("Router")}
        registered = []
        for node, call in file.calls():
            router, dot, name = (call.func or "").rpartition(".")
            prefix, view_set = pyast.string_value(call.arg(0, "prefix")), pyast.dotted(call.arg(1, "viewset"))
            if dot and name == "register" and router in routers and prefix is not None and view_set is not None:
                registered.append([router, prefix, view_set, _line(node)])
        out |= {"routers": routers} if routers else {}
        out |= {"registered": registered} if registered else {}
    return out


def _holds_settings(path: str) -> bool:
    name = path.rpartition("/")[2]
    return "settings" in name or "/settings/" in path or name in ("celeryconfig.py", "celery.py")


def _urlpatterns(root: Any) -> Iterator[Any]:
    for child in root.children:
        stmt = child.named_children[0] if child.type == "expression_statement" and child.named_children else child
        if stmt.type in ("assignment", "augmented_assignment"):
            left, right = stmt.child_by_field_name("left"), stmt.child_by_field_name("right")
            if left is not None and pyast.txt(left) == "urlpatterns" and right is not None:
                yield right
        elif stmt.type == "call":
            call = pyast.as_call(stmt)
            if call and call.func in ("urlpatterns.append", "urlpatterns.extend", "urlpatterns.insert"):
                yield from call.args


def _url(value: Any, before: list[Any]) -> Iterator[list[Any]]:
    """What a part of ``urlpatterns`` serves, under the pieces of the route ``before`` it: ["view", pieces, line, view, name],
    ["module", pieces, "orders.urls"], ["named", pieces, "orders_urls"] for ``include(orders_urls)`` and ["router", pieces, "router"] for
    ``router.urls``, which may also be a module of that name inside an ``include`` ("named" then)."""
    if value.type == "binary_operator":  # [...] + router.urls
        for side in (value.child_by_field_name("left"), value.child_by_field_name("right")):
            yield from _url(side, before) if side is not None else ()
        return
    if value.type in ("list", "tuple"):
        for item in value.named_children:
            yield from _url(item, before)
        return
    if value.type == "attribute" and pyast.txt(value).endswith(".urls"):
        yield ["router", before, pyast.txt(value).rsplit(".", 1)[0]]
        return
    call = pyast.as_call(value)
    kind = call.func.rsplit(".", 1)[-1] if call is not None and call.func is not None else ""
    if call is None or kind not in DJANGO_ROUTES:
        return
    route, view = pyast.string_value(call.arg(0, "route" if kind == "path" else "regex")), call.arg(1, "view")
    if route is None or view is None:
        return
    pieces = [*before, [route, DJANGO_ROUTES[kind]]]
    included = pyast.as_call(view)
    if included is None or included.func is None or included.func.rsplit(".", 1)[-1] != "include":
        yield ["view", pieces, _line(call.node), _view(view), pyast.string_value(call.kwargs.get("name"))]
        return
    target = included.arg(0, "arg")
    if target is not None and target.type == "tuple" and target.named_children:
        target = target.named_children[0]
    if target is None:
        return
    if target.type in ("list", "tuple"):
        yield from _url(target, pieces)
    elif (module := pyast.string_value(target)) is not None:
        yield ["module", pieces, module]
    elif (ref := pyast.dotted(target)) is not None:
        yield ["named", pieces, ref]


def _view(view: Any) -> dict[str, Any]:
    """``text``: the view as written. ``of_class``: the class of ``OrderView.as_view()``, with the ``actions`` of a view set's
    ``as_view({"get": "list"})``. ``ref``: the name of any other."""
    out: dict[str, Any] = {"text": pyast.txt(view)[:120]}
    call = pyast.as_call(view)
    if call is not None and call.func is not None and call.func.endswith(".as_view"):
        out["of_class"] = call.func.rsplit(".", 1)[0]
        pairs = call.args[0].named_children if call.args and call.args[0].type == "dictionary" else ()
        read = ([pyast.string_value(pair.child_by_field_name(side)) for side in ("key", "value")] for pair in pairs)
        out |= {"actions": found} if (found := [pair for pair in read if all(pair)]) else {}
    elif (ref := pyast.dotted(view)) is not None:
        out["ref"] = ref
    return out


def view_actions(file: PyFile) -> dict[str, list[Any]]:
    """The ``@action(...)`` methods of each view set, by the class's local name: [name, local name, line, detail, methods, url_path]."""
    out: dict[str, list[Any]] = {}
    for d in pyast.iter_definitions(file.root) if file.has(b"action") else ():
        for dec in d.decorators if d.kind == "function" and d.parent_class is not None else ():
            name, call = pyast.decorator_call(dec)
            if name == "action" and call is not None:
                detail = pyast.txt(call.kwargs.get("detail")) == "True"
                url_path = pyast.string_value(call.kwargs.get("url_path")) or d.name
                out.setdefault(d.parent_class or "", []).append([d.name, d.local, _line(dec), detail, _methods(call) or ["get"], url_path])
    return out


# -- requests of a test client --

_VERBS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
_CLIENT_MAKERS = frozenset({"TestClient", "AsyncClient", "Client", "APIClient", "test_client"})
_BY_NAME = frozenset({"reverse", "reverse_lazy", "url_for", "url_path_for"})  # a path built from a route name
_REQUEST = re.compile(rb"\.(?:get|post|put|patch|delete|head|options)\(")


def _requests(file: PyFile) -> list[Any]:
    """[METHOD, path, route name, the function that asks, line, number of arguments] of each request in a test file."""
    if not is_test_path(file.path) or b"lient" not in file.source or not _REQUEST.search(file.source) or file.root is None:
        return []
    return list(_Requests(file.root).read())


class _Requests:
    """One test file's requests, each tied to the test function or method that makes it."""

    def __init__(self, root: Any) -> None:
        self.root = root
        self.defs = [d for d in pyast.iter_definitions(root) if d.kind == "function"]
        self._given: dict[str, list[tuple[str, Any]]] = {}  # a function's local name -> what it gives its names
        self._module = [(name, value) for name, value, _ in pyast.module_assignments(root)]

    def read(self) -> Iterator[list[Any]]:
        for node in pyast.walk(self.root, frozenset({"call"})):
            fn, call = node.child_by_field_name("function"), pyast.as_call(node)
            if call is None or fn is None or fn.type != "attribute":
                continue
            verb = pyast.txt(fn.child_by_field_name("attribute"))
            owner = pyast.innermost(self.defs, node) if verb in _VERBS else None
            if owner is None or not self._is_client(fn.child_by_field_name("object"), owner):
                continue
            arg = call.arg(0, "url") or call.kwargs.get("path")
            path, name = self._path(arg, node, owner, PATH_DEPTH), self._route_name(arg, node, owner, PATH_DEPTH)
            if path is not None or name is not None:
                yield [verb.upper(), path, name, owner.local, _line(node), len(node.child_by_field_name("arguments").named_children)]

    def _is_client(self, receiver: Any, owner: pyast.Definition) -> bool:
        if receiver is None:
            return False
        if pyast.as_call(receiver) is not None:
            return _makes_a_client(receiver)
        name = pyast.dotted(receiver)
        if name is None or "client" in name.rsplit(".", 1)[-1].lower():
            return name is not None
        return any(name == bound and _makes_a_client(value) for bound, value in [*self._bindings(owner), *self._module])

    def _bindings(self, owner: pyast.Definition) -> list[tuple[str, Any]]:
        key = f"{owner.local}:{owner.node.start_byte}"
        if key not in self._given:
            self._given[key] = list(_bindings(owner.node))
        return self._given[key]

    def _local_value(self, name: str, at: Any, owner: pyast.Definition) -> Any | None:
        """The value last assigned to *name* in the function around *at*, before *at*."""
        values = [v for n, v in self._bindings(owner) if n == name and v.end_byte <= at.start_byte]
        return values[-1] if values else None

    def _path(self, node: Any, at: Any, owner: pyast.Definition, depth: int) -> Said:
        """As :func:`said`, a plain name also with what the function gave it before *at*."""
        if node is None or depth < 0 or node.type == "call":
            return said(node) if node is not None and node.type != "call" else None
        out = said(node)
        if out is not None and out[0] == "+":
            return ["+", *(self._path(node.child_by_field_name(side), at, owner, depth - 1) for side in ("left", "right"))]
        if node.type == "identifier" and out is not None:
            before = self._path(self._local_value(pyast.txt(node), at, owner), at, owner, depth - 1) if depth > 0 else None
            return [*out, before] if before is not None else out
        return out

    def _route_name(self, node: Any, at: Any, owner: pyast.Definition, depth: int) -> Said:
        """The route name a request's path is built from (``reverse("orders:detail")``), directly or through a local name."""
        if node is None or depth < 0:
            return None
        if node.type == "identifier":
            return self._route_name(self._local_value(pyast.txt(node), at, owner), at, owner, depth - 1)
        call = pyast.as_call(node)
        if call is None or (call.func or "").rsplit(".", 1)[-1] not in _BY_NAME:
            return None
        return said(call.arg(0, "viewname"))


def _makes_a_client(value: Any) -> bool:
    call = pyast.as_call(value)
    return call is not None and (call.func or "").rsplit(".", 1)[-1] in _CLIENT_MAKERS


def _bindings(node: Any) -> Iterator[tuple[str, Any]]:
    """(name, value) for each ``name = value`` and ``with value as name`` in *node*, nested ones too."""
    for n in pyast.walk(node, frozenset({"assignment", "as_pattern"})):
        target, value = _bound(n)
        if target is not None and target.type == "identifier" and value is not None:
            yield pyast.txt(target), value


def _bound(node: Any) -> tuple[Any | None, Any | None]:
    if node.type == "assignment":
        return node.child_by_field_name("left"), node.child_by_field_name("right")
    alias = node.child_by_field_name("alias")
    target = next((c for c in alias.named_children), None) if alias is not None else None
    return target, next((c for c in node.named_children if c is not alias), None)


# -- calls past decorators --


def _unwraps(file: PyFile) -> dict[str, list[Any]]:
    """``lines``: those that say ``__wrapped__``, so that a function which reads it is known. ``names``: [name, helper, function] of each
    module-level ``name = helper(function)``, the helper "" for ``name = function.__wrapped__``. ``calls``: [helper, function or None, who
    calls, line] of each such call, and of each call of one of these names."""
    if not file.has(b"__wrapped__", b"unwrap"):
        return {}
    lines = [n for n, line in enumerate(file.source.splitlines(), 1) if b"__wrapped__" in line]
    names = [
        [name, *found]
        for name, value, _ in pyast.module_assignments(file.root)
        if (found := _handed(value)) is not None and found[1] is not None
    ]
    given = {name for name, _helper, _function in names}
    defs = [d for d in pyast.iter_definitions(file.root) if d.kind == "function"]
    calls = []
    for node in pyast.walk(file.root, frozenset({"call", "attribute"})):
        found = _handed(node)
        if found is not None and (found[1] is not None or found[0] in given) and (owner := pyast.innermost(defs, node)) is not None:
            calls.append([*found, owner.local, _line(node)])
    return _without_empty(lines=lines, names=names, calls=calls)


def _handed(node: Any) -> tuple[str, str | None] | None:
    """("", ``X``) for ``X.__wrapped__``, (``h``, ``X``) for ``h(X)``; None in the place of what has no name."""
    if node.type == "attribute":
        is_it = pyast.txt(node.child_by_field_name("attribute")) == "__wrapped__"
        return ("", pyast.dotted(node.child_by_field_name("object"))) if is_it else None
    call = pyast.as_call(node)
    if call is None or call.func is None:
        return None
    return call.func, pyast.dotted(call.args[0]) if call.args else None


_FINDERS: dict[str, Callable[[PyFile], Any]] = {
    "fastapi": _fastapi, "flask": _flask, "starlette": _starlette, "django": _django, "requests": _requests, "unwraps": _unwraps,
}  # fmt: skip


# -- asked where .code-intel.toml names route decorators ---------------------------------------------------------


def decorated(file: PyFile) -> list[Any]:
    """[the function's local name, line, decorator, its arguments, those by keyword] of each decorator that is called; an argument that is no
    plain text is None."""
    out = []
    for d in pyast.iter_definitions(file.root) if file.root is not None else ():
        for dec in d.decorators if d.kind == "function" else ():
            name, call = pyast.decorator_call(dec)
            if name is not None and call is not None:
                by_keyword = {key: pyast.string_value(value) for key, value in call.kwargs.items()}
                out.append([d.local, _line(dec), name, [pyast.string_value(arg) for arg in call.args], by_keyword])
    return out
