"""What one Python file says to the framework stage, as plain data: its routes, mounts, requests and constants.

The stage looks at every file in an update too, since a prefix that one file gives moves the routes of another. But what a file itself says
changes with that file alone. So a reader of this module reads it once, and :meth:`FrameworkCtx.note` keeps what it found with the File
node until the file changes.

**A reader gets one file and nothing else**: its path, its text, its import records and its tree (:class:`PyFile`). What needs another file, a setting or the
graph, such as what a name stands for, is left to the finders, which get these notes and no tree. ``test_frameworks_notes.py`` reads every
file alone and in its project and wants the same note.

Expressions are noted as :func:`said` gives them, a name as it is written. What a note holds has to come back from JSON as it was: lists,
no tuples, and mappings by text.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from functools import cached_property
from typing import Any

from tree_sitter import Node as SyntaxNode

from pipeline._call_tracing.scope_syntax import _IMPORTS, _binding_nodes, _body_bindings, _collect_local_bindings
from pipeline._call_tracing.walk import _FileReads
from pipeline.dead_code import is_test_path
from pipeline.frameworks import pyast
from pipeline.py_imports import PyImport, bound_by

#: ``["text", s]``, ``["format", [s or Said, ...]]`` (an f-string), ``["+", Said, Said]``, ``["name", "a.b"]``, for a plain name also what the
#: function gave it before, or ``["call", "a.b" or None, whether it has arguments]``; None for what no finder can read.
Said = list[Any] | None

_DEPTH = 4  # how deep PyIndex.const_str looks into an expression
PATH_DEPTH = 3  # and how many names and sums a request's path is followed through


class PyFile:
    """All that a reader gets."""

    def __init__(self, path: str, source: bytes, parse: Callable[[], Any | None], imports: Sequence[PyImport] = ()) -> None:
        self.imports = imports
        self.path, self.source, self._parse = path, source, parse

    @cached_property
    def root(self) -> Any | None:
        return self._parse()

    @cached_property
    def reads(self) -> _FileReads:
        return _FileReads.of(self.root)

    @cached_property
    def functions(self) -> list[pyast.Definition]:
        return [d for d in pyast.iter_definitions(self.root, functions=True) if d.kind == "function"]

    @cached_property
    def assignments(self) -> list[tuple[str, SyntaxNode]]:
        return list(_assignments(self))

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


def parameters(file: PyFile) -> dict[str, list[list[Any]]]:
    """Of each name that is a parameter: [the function, which argument of a call it is, how it is annotated] for every function that has it."""
    out: dict[str, list[list[Any]]] = {}
    for d in pyast.iter_definitions(file.root, functions=True) if file.root is not None else ():
        for n, (name, annotated, _default) in enumerate(_parameters(d)) if d.kind == "function" else ():
            out.setdefault(name, []).append([d.local, n, annotated])
    return out


def _parameters(d: pyast.Definition) -> list[tuple[str, str | None, Any]]:
    """(name, annotation, default) of each argument that a call gives, so without ``self``."""
    listed, out = d.node.child_by_field_name("parameters"), []
    for p in listed.named_children if listed is not None else ():
        name = (
            p
            if p.type == "identifier"
            else p.child_by_field_name("name") or next((c for c in p.named_children if c.type == "identifier"), None)
        )
        if name is None or p.type not in ("identifier", "typed_parameter", "default_parameter", "typed_default_parameter"):
            continue
        out.append((pyast.txt(name), _annotated(p.child_by_field_name("type")), p.child_by_field_name("value")))
    return out[1:] if d.parent_class is not None and out and out[0][0] in ("self", "cls") else out


def _annotated(node: Any) -> str | None:
    """The one type that an annotation names, also in quotes and where it may be None: ``Flask``, ``Optional[FastAPI]``, ``"FastAPI | None"``."""
    text = re.sub(r"[\s\"']", "", pyast.txt(node)) if node is not None else ""
    if held := re.fullmatch(r"(?:\w+\.)*(?:Optional|Union)\[(.+)\]", text):
        text = held[1].replace(",", "|")
    named = [one for one in text.split("|") if one != "None"]
    return named[0] if len(named) == 1 and re.fullmatch(r"[A-Za-z_][\w.]*", named[0]) else None


def same_as(file: PyFile) -> dict[str, str]:
    """``self.app = app``: the names that are given what another name has."""
    out: dict[str, str] = {}
    for name, value in file.assignments if file.root is not None else ():
        other = pyast.dotted(value) if value.type in ("identifier", "attribute") else None
        if other is not None and other != name:
            out.setdefault(name, other)
    return out


def returns(file: PyFile) -> dict[str, dict[str, Any]]:
    """What each function gives back, a fixture by ``yield``, too: ``says`` its annotation, ``gives`` ``["name", "app"]``, ``["call", "Flask"]`` or
    None for any other expression."""
    out: dict[str, dict[str, Any]] = {}
    for d in pyast.iter_definitions(file.root) if file.root is not None else ():
        if d.kind != "function" or d.local in out:
            continue
        gives: list[list[str] | None] = []
        inner = [n for n in pyast.walk(d.node, {"function_definition", "lambda"}) if n.id != d.node.id]
        for n in pyast.walk(d.node, {"return_statement", "yield"}):
            if n.named_children and not any(i.start_byte <= n.start_byte < i.end_byte for i in inner):
                value, call = n.named_children[0], pyast.as_call(n.named_children[0])
                name = call.func if call is not None else pyast.dotted(value)
                gives.append(["call" if call is not None else "name", name] if name else None)
        says = _annotated(d.node.child_by_field_name("return_type"))
        if gives or says:
            out[d.local] = {"says": says, "gives": gives}
    return out


def handed(file: PyFile) -> dict[str, list[list[Any]]]:
    """By the last name of what is called: [the line, the names that stand as its arguments, those by keyword]; None for what is no name."""
    out: dict[str, list[list[Any]]] = {}
    for node, call in file.calls() if file.root is not None else ():
        by_place, by_name = [pyast.dotted(a) for a in call.args], {k: pyast.dotted(v) for k, v in call.kwargs.items()}
        if any(by_place) or any(by_name.values()):
            out.setdefault((call.func or "").rpartition(".")[2], []).append([_line(node), by_place, by_name])
    return out


_PREFIXES = ("prefix", "url_prefix")
_GIVES_ANEW = {"assignment": "left", "augmented_assignment": "left", "named_expression": "name", "for_statement": "left"}


def _given_anew(d: pyast.Definition) -> set[str]:
    """The names and the attributes that a function gives a value."""
    left = [n.child_by_field_name(_GIVES_ANEW[n.type]) for n in pyast.walk(d.node, set(_GIVES_ANEW))]
    return {pyast.txt(one).rpartition(".")[2] for node in left if node is not None for one in pyast.walk(node, {"identifier", "attribute"})}


def _gives_rest(d: pyast.Definition, listed: Any, arguments: Any) -> bool | None:
    """Whether ``**more`` goes on as it came. None where something else goes on, or where it is used on the way, ``more.setdefault(..)``."""
    given = [c.named_children[0] for c in arguments.named_children if c.type == "dictionary_splat"] if arguments is not None else []
    if not given:
        return False
    taken = next((c for c in listed.named_children if c.type == "dictionary_splat_pattern"), None) if listed is not None else None
    name = pyast.txt(taken.named_children[0]) if taken is not None else None
    uses = sum(pyast.txt(n) == name for n in pyast.walk(d.node.child_by_field_name("body"), {"identifier"}))
    return True if [pyast.txt(one) for one in given] == [name] and uses == 1 else None


def inits(file: PyFile) -> dict[str, dict[str, Any]]:
    """How the ``__init__`` of each class hands a prefix on to the class above: ``takes`` its parameters with their defaults, ``rest`` whether it
    takes any other, ``gives`` what it hands on as a prefix, ``gives_rest`` whether the others, just as they came (None: they, or a part of them, are
    not what came), ``calls`` whether it calls the one above, once, and ``sets`` the prefixes that it sets itself, on the object or by the name."""
    out: dict[str, dict[str, Any]] = {}
    for d in pyast.iter_definitions(file.root) if file.root is not None else ():
        if d.kind != "function" or d.name != "__init__" or d.parent_class is None or d.parent_class in out:
            continue
        listed = d.node.child_by_field_name("parameters")
        above = [n for n in pyast.walk(d.node, {"call"}) if pyast.txt(n.child_by_field_name("function")).endswith(".__init__")]
        call = pyast.as_call(above[0]) if len(above) == 1 else None
        arguments = above[0].child_by_field_name("arguments") if call is not None else None
        out[d.parent_class] = {
            "takes": [
                [name, None if default is None or default.type == "none" else [said(default)]] for name, _, default in _parameters(d)
            ],
            "rest": any(c.type == "dictionary_splat_pattern" for c in listed.named_children) if listed is not None else False,
            "gives": {k: said(v) for k, v in call.kwargs.items() if k in _PREFIXES} if call is not None else {},
            "gives_rest": _gives_rest(d, listed, arguments),
            "calls": call is not None,
            "sets": sorted(set(_PREFIXES).intersection(_given_anew(d))),
        }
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


def _flask_route(verb: str, call: pyast.Call, *, name_only: bool = False) -> list[list[str]]:
    rule = call.arg(0, "rule")
    path = pyast.string_value(rule)
    if path is None and (not name_only or rule is None):
        return []
    if verb == "route":
        return [[m.upper(), path or ""] for m in _methods(call) or ["GET"]]
    return [[verb.upper(), path or ""]] if verb in ("get", "post", "put", "delete", "patch") else []


def _fastapi(file: PyFile) -> dict[str, list[Any]]:
    def model(call: pyast.Call) -> dict[str, str]:
        shape = call.kwargs.get("response_model")
        return {"response_model": pyast.txt(shape).strip("\"'")} if shape is not None else {}

    return _with_made(
        file,
        FASTAPI_OBJECTS,
        "prefix",
        objects=_routers(file, FASTAPI_OBJECTS, "prefix"),
        mounts=_mounts(file, "include_router", "router", "prefix"),
        routes=_decorated_routes(file, (*_FASTAPI, b"@router.", b"@app."), _fastapi_route, model),
    )


def _flask(file: PyFile) -> dict[str, list[Any]]:
    return _with_made(
        file,
        FLASK_OBJECTS,
        "url_prefix",
        objects=_routers(file, FLASK_OBJECTS, "url_prefix"),
        mounts=_mounts(file, "register_blueprint", "blueprint", "url_prefix"),
        routes=_decorated_routes(file, _FLASK, _flask_route, lambda _call: {}),
        rules=_url_rules(file),
    )


_FASTAPI = (b"fastapi", b"APIRouter", b"FastAPI")
_FLASK = (b"flask", b"Flask", b"Blueprint", b"quart")
FASTAPI_OBJECTS = {"FastAPI": "app", "APIRouter": "router"}  # constructor -> what it makes
FLASK_OBJECTS = {"Flask": "app", "Blueprint": "router", "Quart": "app"}


#: ``@admin.get("/orders")``: a route may stand on a router of the project's own class, in a file without a word of the framework
_ROUTE = re.compile(rb"""@[\w.]+\.\w+\(\s*(?:(?:path|rule)\s*=\s*)?["'](?:/|["'])""")


def _with_made(file: PyFile, constructors: dict[str, str], prefix_kw: str, **found: list[Any]) -> dict[str, list[Any]]:
    """What was found, and as ``made`` the objects that no constructor of the framework makes: [name, what makes it, its prefix, whether it is
    given one, how many arguments stand before the named ones]. Whether that is a class of the project under a router, another file may say."""
    known = {name for name, *_ in found["objects"]}
    used = {n for row in found["mounts"] for n in row[:2]} | {row[0] for key in ("routes", "rules") for row in found.get(key, ())}
    made: dict[str, list[Any]] = {}
    if used or prefix_kw.encode() + b"=" in file.source:
        for name, value in file.assignments if file.root is not None else ():
            call = pyast.as_call(value)
            if call is None or call.func is None or name in known or name in made or call.func.rsplit(".", 1)[-1] in constructors:
                continue
            if name in used or prefix_kw in call.kwargs:
                prefix = call.kwargs.get(prefix_kw)
                made[name] = [name, call.func, said(prefix), prefix is not None, len(call.args)]
    return _without_empty(**found, made=list(made.values()))


_BLOCKS = frozenset({"if_statement", "with_statement", "try_statement", "for_statement", "while_statement"})


def _assignments(file: PyFile) -> Iterator[tuple[str, Any]]:
    """At module level first, there also under ``if``, ``with`` and ``try``, then in functions."""
    yield from ((name, value) for name, value, _ in pyast.module_assignments(file.root))
    for block in file.root.children if file.root is not None else ():
        for node in pyast.walk(block, {"assignment"}) if block.type in _BLOCKS else ():
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            if left is not None and left.type == "identifier" and right is not None:
                yield pyast.txt(left), right
    yield from _nested_assignments(file.reads)


def _routers(file: PyFile, constructors: dict[str, str], prefix_kw: str) -> list[Any]:
    """[name, constructor, its prefix, whether it is given one] of each name that a constructor's object is given to, a name once: at module
    level first, then in functions (``app = Flask(__name__)`` in ``create_app``)."""
    if not file.has(*map(str.encode, constructors)):
        return []
    out: dict[str, list[Any]] = {}
    for name, value in file.assignments:
        call = pyast.as_call(value)
        made_by = call.func.rsplit(".", 1)[-1] if call is not None and call.func is not None else ""
        if call is not None and made_by in constructors and name not in out:
            prefix = call.kwargs.get(prefix_kw)
            out[name] = [name, made_by, said(prefix), prefix is not None]
    return list(out.values())


def _nested_assignments(reads: _FileReads) -> Iterator[tuple[str, SyntaxNode]]:
    """``name = value`` and ``self.name = value`` inside function bodies (any depth), in source order."""
    for fn in reads.nodes:
        if fn.type != "function_definition" or (body := fn.child_by_field_name("body")) is None:
            continue
        for node in reads.under(body):
            if node.type != "assignment":
                continue
            left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
            name = pyast.dotted(left) if left is not None and left.type in ("identifier", "attribute") else None
            if name is not None and right is not None and ("." not in name or re.fullmatch(r"self\.\w+", name)):
                yield name, right


def _calls_named(file: PyFile, names: set[str]) -> Iterator[tuple[SyntaxNode, pyast.Call]]:
    """Look up the written name first. Only a callee in the syntax tree can supply arguments."""
    root = file.root
    if root is None:
        return
    ends = {name.rpartition(".")[2].encode() for name in names}
    sites: list[SyntaxNode] = []
    for word in ends:
        for hit in re.finditer(re.escape(word), file.source):
            node = root.descendant_for_byte_range(*hit.span())
            if node is None or node.type != "identifier" or node.start_byte != hit.start() or node.end_byte != hit.end():
                continue
            parent = node.parent
            if parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute") == node:
                node, parent = parent, parent.parent
            if parent is not None and parent.type == "call" and parent.child_by_field_name("function") == node:
                sites.append(parent)
    for site in sorted(sites, key=lambda n: n.start_byte):
        call = pyast.as_call(site)
        if call is not None:
            yield site, call


def _mounts(file: PyFile, mount: str, child_kw: str, prefix_kw: str, *, unread: list[int] | None = None) -> list[Any]:
    """[what it is mounted on, what is mounted, the prefix, whether there is one, the function around it] of each
    ``app.include_router(orders.router, prefix="/orders")``, and in a loop over names of each that it goes through."""
    out, functions = [], None
    for node, call in _calls_named(file, {mount}) if file.has(mount.encode()) else ():
        on, dot, name = (call.func or "").rpartition(".")
        child, prefix = call.arg(0, child_kw), call.kwargs.get(prefix_kw)
        if unread is not None and (not dot or pyast.dotted(child) is None or _conditional(node)):
            unread.append(_line(node))
        if not dot or name != mount or pyast.dotted(child) is None:
            continue
        if functions is None:
            functions = file.functions
        around = pyast.innermost(functions, node)
        for each in _each_time(file, node):
            held, _, rest = (pyast.dotted(child) or "").partition(".")
            mounted = pyast.dotted(each.get(held)) if held in each else held
            given = each.get(pyast.txt(prefix), prefix) if prefix is not None else None
            if mounted is not None:
                row = [on, f"{mounted}.{rest}" if rest else mounted, said(given), prefix is not None, around.local if around else ""]
                if unread is not None:
                    row.extend(_written_name(call.kwargs.get(key)) for key in ("name", "name_prefix"))
                    row.append(_line(node))
                out.append(row)
            elif unread is not None:
                unread.append(_line(node))
    return out


def _written_name(node: SyntaxNode | None) -> str | None:
    """None for an omitted argument, an empty string for a supplied name that is unknown."""
    return (pyast.string_value(node) or "") if node is not None else None


def module_bindings(file: PyFile) -> list[str]:
    """Module names bound by code other than imports, also in an intermediate re-export."""
    bound, _, _ = _body_bindings(file.root, None)
    return sorted(bound)


def _conditional(node: SyntaxNode) -> bool:
    while (parent := node.parent) is not None and parent.type not in ("function_definition", "module"):
        if parent.type in (
            "if_statement",
            "for_statement",
            "while_statement",
            "try_statement",
            "match_statement",
            "conditional_expression",
            "boolean_operator",
        ):
            return True
        node = parent
    return False


_CONTEXT_SWITCH = re.compile(rb"\b(?:app_context|request_context|test_request_context|push)\b")


def _url_use_scope(
    node: SyntaxNode,
    ref: str,
    functions: dict[int, str],
    lambda_bindings: dict[int, frozenset[str]],
) -> str | None:
    """A function binds its body. Its defaults and annotation expressions use the surrounding scope."""
    name = ref.partition(".")[0]
    while (parent := node.parent) is not None:
        if parent.type == "with_statement":
            return None
        if parent.type in ("function_definition", "lambda") and parent.child_by_field_name("body") == node:
            if parent.type == "function_definition":
                body = node.text
                return None if body is None or _CONTEXT_SWITCH.search(body) else functions.get(parent.id)
            if parent.id not in lambda_bindings:
                local, _ = _collect_local_bindings(parent)
                lambda_bindings[parent.id] = local
            if name in lambda_bindings[parent.id]:
                return None
        node = parent
    return ""


# Only a dotted decorator call can name a route. Leave continued heads to the parser.
_FLASK_DECORATOR = re.compile(rb"@[^@(\r\n]*(?:\.\s*(?:route|get|post|put|delete|patch)\b|\\)")


def flask_link_names(file: PyFile) -> dict[str, list]:
    """Facts for Flask endpoint references, cached independently of the HTTP test-request notes."""
    builders = set()
    # Imports are candidate spellings only. The finder resolves their scopes and class ancestry on every build.
    constructors = set()
    for record in file.imports:
        for local, imported in bound_by(record).items():
            if imported in ("flask", "quart"):
                builders.add(local + ".url_for")
            elif imported in ("flask.url_for", "quart.url_for"):
                builders.add(local)
            constructors.add(local)
    has_objects = any(word in file.source for word in (b"Flask", b"Blueprint", b"Quart"))
    has_routes = _FLASK_DECORATOR.search(file.source) is not None
    has_rules = b"add_url_rule" in file.source
    has_mounts = b"register_blueprint" in file.source
    if not (builders or has_objects or has_mounts or has_rules or has_routes) or file.root is None:
        return {}
    definitions = list(pyast.iter_definitions(file.root)) if builders or has_objects else []
    functions = [d for d in definitions if d.kind == "function"]
    constructors.update(d.local.partition(".")[0] for d in definitions if d.kind == "class")
    use_sites = []
    rules = []
    for node, call in _calls_named(file, builders | {"add_url_rule"}):
        ref = call.func
        if not ref or (ref not in builders and not ref.endswith(".add_url_rule")):
            continue
        if ref.endswith(".add_url_rule"):
            endpoint = _written_name(call.arg(1, "endpoint"))
            made = pyast.as_call(call.arg(2, "view_func"))
            if endpoint is None and made is not None and (made.func or "").endswith(".as_view"):
                endpoint = _written_name(made.arg(0, "name")) or ""
            around = pyast.innermost(file.functions, node)
            rules.append([_line(node), "" if _conditional(node) else endpoint, around.local if around else ""])
        elif endpoint := _written_name(call.arg(0, "endpoint")):
            owner = pyast.innermost(functions, node)
            if owner is not None:
                use_sites.append((ref, endpoint, owner, node))

    objects = []
    if has_objects:
        assigned: Counter[tuple[str, str]] = Counter()
        # A nested assignment is visible in each enclosing body. Count its syntax node once,
        # in the same scope that register_blueprint and its callers use.
        seen: set[int] = set()
        for name, value in file.assignments:
            if value.id in seen:
                continue
            seen.add(value.id)
            around = pyast.innermost(file.functions, value)
            local = around.local if around else ""
            assigned[local, name] += 1
            if value.type != "call":
                continue
            ref = pyast.dotted(value.child_by_field_name("function"))
            if ref and ref.partition(".")[0] in constructors and (call := pyast.as_call(value)) is not None:
                objects.append([name, ref, _written_name(call.arg(0, "name")), local, _line(value)])
        objects = [item for item in objects if assigned[item[3], item[0]] == 1]

    def endpoint_name(call: pyast.Call) -> dict[str, str]:
        name = "" if _conditional(call.node) else _written_name(call.kwargs.get("endpoint"))
        return {"name": name} if name is not None else {}

    decorations = _decorated_routes(
        file, _FLASK, lambda verb, call: _flask_route(verb, call, name_only=True), endpoint_name, look=has_routes
    )
    rules.extend([line, more.get("name"), local.rpartition(".")[0]] for _, _, local, line, more in decorations)
    named = [[recv, local, line] for recv, _, local, line, _ in decorations]
    unread: list[int] = []
    mounts = _mounts(file, "register_blueprint", "blueprint", "url_prefix", unread=unread)
    if not (objects or mounts or use_sites or rules):
        return _without_empty(unread=unread)
    reads = file.reads
    scope_functions = file.functions
    scopes_by_id = {function.node.id: function.local for function in scope_functions}
    lambda_bindings: dict[int, frozenset[str]] = {}
    uses = []
    for ref, endpoint, owner, node in use_sites:
        if (scope := _url_use_scope(node, ref, scopes_by_id, lambda_bindings)) is not None:
            uses.append([ref, endpoint, owner.local, scope, _line(node)])
    affected = {row[4] for row in mounts} | {owner for _, _, owner in rules}
    affected.update(row[3] for row in objects)
    affected.update(row[3] for row in uses)
    scopes = []
    bound, _, _ = _body_bindings(file.root, reads.nodes)
    for name in tuple(affected):
        while "." in name:
            name = name.rpartition(".")[0]
            affected.add(name)
    for function in scope_functions:
        if function.local in affected:
            body = function.node.child_by_field_name("body")
            found = reads.under(body) if body is not None else []
            bindings, imported = _collect_local_bindings(function.node, found)
            imports = (
                [[_line(statement), statement.parent == body] for statement in _binding_nodes(body, found) if statement.type in _IMPORTS]
                if body is not None
                else []
            )
            scopes.append([function.local, sorted(bindings), sorted(imported), imports])
    ranges = [[f.local, f.node.start_point.row + 1, f.node.end_point.row + 1] for f in scope_functions] if objects else []
    return _without_empty(
        objects=objects,
        uses=uses,
        rules=rules,
        mounts=mounts,
        scopes=scopes,
        bound=sorted(bound),
        named=named,
        ranges=ranges,
        unread=unread,
    )


def _each_time(file: PyFile, node: Any) -> list[dict[str, Any]]:
    """What the names of the loops around a node are each time: of ``for one in (orders, bills)`` and of ``for one, at in ((orders, "/o"), ..)``, also
    over a list that the module gives a name. Once, with no name, where there is no such loop."""
    while (node := node.parent) is not None:
        if node.type not in ("for_statement", "list_comprehension", "generator_expression"):
            continue
        loop = node if node.type == "for_statement" else next((c for c in node.named_children if c.type == "for_in_clause"), node)
        left, right = loop.child_by_field_name("left"), loop.child_by_field_name("right")
        if right is not None and right.type == "identifier":
            right = next((value for name, value, _ in pyast.module_assignments(file.root) if name == pyast.txt(right)), None)
        if left is None or right is None or right.type not in ("list", "tuple", "set"):
            continue
        names = [pyast.txt(c) for c in left.named_children] if left.type in ("pattern_list", "tuple_pattern") else [pyast.txt(left)]
        rows = [one for one in right.named_children if one.type != "comment"]
        if len(names) == 1:
            return [{names[0]: one} for one in rows]
        if all(one.type in ("tuple", "list") and len(one.named_children) == len(names) for one in rows):
            return [dict(zip(names, one.named_children, strict=True)) for one in rows]
    return [{}]


def _has_routes(file: PyFile, markers: tuple[bytes, ...]) -> bool:
    """Whether to look for routes of a framework with these words: also in a file with none of any framework's, if something looks like one."""
    other = any(word in file.source for word in (*_FASTAPI, *_FLASK))
    return file.has(*markers) or (not other and _ROUTE.search(file.source) is not None and file.root is not None)


def _decorated_routes(
    file: PyFile,
    markers: tuple[bytes, ...],
    route: Callable[[str, pyast.Call], list[list[str]]],
    more: Callable[[pyast.Call], dict[str, str]],
    *,
    look: bool | None = None,
) -> list[Any]:
    """[receiver, [[METHOD, path]], the function's local name, line, what else its endpoint holds] of each ``@router.get("/x")``."""
    out = []
    if look is None:
        look = _has_routes(file, markers)
    for d in file.functions if look else ():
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
