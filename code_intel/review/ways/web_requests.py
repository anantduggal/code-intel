"""Other files that can exercise a changed handler's HTTP contract."""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from functools import cached_property
from html.parser import HTMLParser
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from tree_sitter import Node as SyntaxNode
from tree_sitter import Parser, Tree

from code_intel.constants import EdgeType
from code_intel.graph import places_of
from code_intel.review import unread
from code_intel.review.checks import span
from code_intel.review.ways import Place
from code_intel.review.ways.links import one_line
from code_intel.review.word_search import lines_matching
from code_intel.review.written import _grammar
from pipeline.api_client_mapper import _MAX_POSSIBLE
from pipeline.frameworks.route_match import ANY, RouteTable, path_parts
from pipeline.frameworks.test_clients import _by_name, _names, _Route

if TYPE_CHECKING:
    from code_intel.models import Node
    from code_intel.review.checks import Context, Index
    from code_intel.review.sources import Snapshot
    from code_intel.review.ways.links import Around

_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
_CALLS = frozenset({"call", "call_expression"})
_PAYLOADS = frozenset({"object", "dictionary", "struct_expression", "composite_literal"})
_CALLBACKS = frozenset({"func_literal", "closure_expression", "lambda", "arrow_function", "function_expression"})
_CLIENTS = frozenset({".go", ".py", ".rs", ".rb", ".php", ".java", ".cs"})
_VERBS = "|".join(sorted(_METHODS))
_REGISTRATIONS = rf"(^|[^[:alnum:]_])({_VERBS}|handle|handlefunc|route|methods|combo)[[:space:]]*\("
_FUNCTIONS = frozenset(
    {
        "arrow_function",
        "closure_expression",
        "func_literal",
        "function_declaration",
        "function_definition",
        "function_expression",
        "function_item",
        "lambda",
        "method_declaration",
        "method_definition",
    }
)
_MARKUP = r"<(form|a)([[:space:]>]|$)"
_CLIENT_CALL = rf"(^|[^[:alnum:]_])({_VERBS})[[:space:]]*\("
_NAMED = re.compile(r"""(?:\burl_for\s*\(\s*|{%\s*url\s+)['"]([^'"]+)['"]""")
_SUBSTITUTION = re.compile(r"{{.*?}}|{%.*?%}|<%.*?%>")
_PARAMETER = re.compile(r"(?<=/):([\w-]+)|<(?:(?:\w+):)?([\w-]+)>|{([\w-]+):[^}]+}")


def _text(node: SyntaxNode | None) -> str:
    return (node.text or b"").decode(errors="replace") if node is not None else ""


def _walk(node: SyntaxNode) -> Iterator[SyntaxNode]:
    stack = [node]
    while stack:
        item = stack.pop()
        yield item
        stack.extend(reversed(item.named_children))


def _function(call: SyntaxNode) -> str:
    source = _text(call.child_by_field_name("function"))
    return re.split(r"\.|::|->", source)[-1].strip()


def _arguments(call: SyntaxNode) -> list[SyntaxNode]:
    args = call.child_by_field_name("arguments")
    return [n for n in args.named_children if n.type != "comment"] if args is not None else []


def _string(node: SyntaxNode) -> str | None:
    text = _text(node)
    if len(text) > 1 and text[0] in "\"'`" and text[-1] == text[0]:
        return text[1:-1]


class _Code:
    def __init__(self, side: Snapshot) -> None:
        self.side = side
        self.trees: dict[str, Tree | None] = {}
        self.calls: dict[str, list[SyntaxNode]] = {}

    def in_file(self, path: str) -> list[SyntaxNode]:
        if path not in self.calls:
            grammar = _grammar(path)
            tree = Parser(grammar).parse(self.side.source(path)) if grammar is not None else None
            self.trees[path] = tree
            self.calls[path] = [n for n in _walk(tree.root_node) if n.type in _CALLS] if tree is not None else []
        return self.calls[path]

    def definition(self, symbol: Node) -> SyntaxNode | None:
        tree = self.trees.get(symbol.file_path)
        if symbol.file_path not in self.trees:
            self.in_file(symbol.file_path)
            tree = self.trees[symbol.file_path]
        if tree is None:
            return None
        start, end = span(symbol)
        pending = [tree.root_node]
        while pending:
            node = pending.pop()
            if node.end_point.row + 1 < start or node.start_point.row + 1 > end:
                continue
            if node.type in _FUNCTIONS and node.start_point.row + 1 >= start:
                name = node.child_by_field_name("name")
                if name is None and node.parent is not None:
                    name = node.parent.child_by_field_name("name")
                if _text(name) == symbol.name or (name is None and node.start_point.row + 1 == start):
                    return node
            pending.extend(reversed(node.named_children))
        return None


def _parameters(fn: SyntaxNode) -> tuple[set[str], tuple[str, ...]]:
    names: set[str] = set()
    types = []
    explicit = fn.child_by_field_name("parameters")
    one = fn.child_by_field_name("parameter")
    for parameter in explicit.named_children if explicit is not None else (one,) if one is not None else ():
        bindings = parameter.children_by_field_name("name")
        if not bindings:
            pattern = parameter.child_by_field_name("pattern")
            bindings = [pattern] if pattern is not None else [parameter] if parameter.type == "identifier" else parameter.named_children[:1]
        names.update(_text(n) for binding in bindings for n in _walk(binding) if n.type in {"identifier", "self"})
        annotation = "".join(_text(parameter.child_by_field_name("type")).split())
        types.append(annotation)
    return names, tuple(types)


def _mentions(node: SyntaxNode | None, names: set[str]) -> bool:
    return node is not None and any(item.type in {"identifier", "self"} and _text(item) in names for item in _walk(node))


def _on_boundary(call: SyntaxNode, body: SyntaxNode, names: set[str]) -> bool | None:
    """True for a returned value, False for an operation on a handler parameter, None for another call."""
    if call == body or (body.type == "block" and body.named_children and call == body.named_children[-1]):
        return True  # expression-bodied functions and Rust's tail expression
    parent = call.parent
    while parent is not None and parent != body:
        if parent.type in _CALLS:
            return None  # the outer operation supplies the request or response
        if parent.type == "return_statement":
            return True
        parent = parent.parent
    function = call.child_by_field_name("function")
    if _mentions(function, names) or any(a.type not in _CALLS and _mentions(a, names) for a in _arguments(call)):
        return False
    return None


def _exchange(fn: SyntaxNode, params: set[str]) -> Iterator[tuple[SyntaxNode, bool]]:
    body = fn.child_by_field_name("body")
    if body is None:
        return
    nodes = [body]
    while nodes:
        node = nodes.pop()
        if node.type in _FUNCTIONS:
            continue
        if (node.type in _CALLS or node.type in _PAYLOADS) and (returned := _on_boundary(node, body, params)) is not None:
            if returned or node.type in _CALLS:
                yield node, returned
        nodes.extend(reversed(node.named_children))


def _keys(node: SyntaxNode) -> Iterator[str]:
    for field in node.named_children:
        if field.type in {"pair", "keyed_element", "field_initializer", "keyword_argument"}:
            key = field.child_by_field_name("key") or field.child_by_field_name("name") or field.child_by_field_name("field")
            if key is not None:
                yield _text(key).strip("\"'")
        elif field.type == "shorthand_property_identifier":
            yield _text(field)


def _operation(call: SyntaxNode) -> Iterator[tuple[str, str | None]]:
    if call.type in _PAYLOADS:
        yield call.type, None
        yield from ((call.type, key) for key in _keys(call))
        return
    # On a chain like json.NewEncoder(w).Encode(x), retain the receiver operation as well as the final call.
    callee = _text(call.child_by_field_name("function"))
    callee = re.sub(r"\([^()]*\)", "()", "".join(callee.split()))
    yield callee, None
    for arg in _arguments(call):
        yield from ((callee, key) for key in _keys(arg))
        if arg.type == "keyword_argument" and (name := arg.child_by_field_name("name")) is not None:
            yield callee, _text(name)


@dataclass(frozen=True)
class _Contract:
    parameters: tuple[str, ...]
    result: str
    returned: Counter[tuple[str, str | None]]
    handed: Counter[tuple[str, str | None]]

    def changed_from(self, before: _Contract) -> bool:
        # A new operation on a parameter can log, validate, or measure the request alongside the same response.
        # Count each site. A branch can stop sending one kind of answer while another branch still sends it.
        return (
            bool(before.result and self.result != before.result)
            or bool(before.returned - self.returned)
            or bool(before.handed - self.handed)
            or bool(Counter(before.parameters) - Counter(self.parameters))
        )


def _contract(code: _Code, symbol: Node) -> _Contract | None:
    fn = code.definition(symbol)
    if fn is None:
        return None
    params, types = _parameters(fn)
    output = fn.child_by_field_name("return_type") or fn.child_by_field_name("result")
    returned: Counter[tuple[str, str | None]] = Counter()
    handed: Counter[tuple[str, str | None]] = Counter()
    for call, is_returned in _exchange(fn, params):
        (returned if is_returned else handed).update(_operation(call))
    return _Contract(types, "".join(_text(output).split()), returned, handed)


def _parts(path: str) -> tuple[str, ...]:
    return path_parts(_PARAMETER.sub(lambda m: "{" + next(g for g in m.groups() if g) + "}", path))


def _endpoint_routes(ix: Index) -> Iterator[_Route]:
    for sid, endpoints in ix.routes.items():
        if (handler := ix.symbols.get(sid)) is None:
            continue
        for ep in endpoints:
            method, _, path = ep.id.removeprefix("endpoint:").partition(":")
            if method in _METHODS or method == "ANY":
                yield _Route(
                    method,
                    _parts(path),
                    sid,
                    handler.file_path,
                    _names(ep, handler),
                    open_prefix=bool((ep.metadata or {}).get("prefix_dynamic")),
                )


def _mentioned_in(side: Snapshot, pattern: str, endings: frozenset[str] = frozenset()) -> set[str]:
    folder, head = side.where_git_looks
    return {file for file, _, _ in lines_matching(folder, head, ["-i", "-E", "-e", pattern], *(f"*{ext}" for ext in sorted(endings)))}


def _call_chain(call: SyntaxNode | None) -> Iterator[SyntaxNode]:
    while call is not None:
        if call.type in _CALLS:
            yield call
        if call.type in {"expression_statement", "block", "statement_list", "return_statement", "let_declaration"}:
            return
        call = call.parent


def _mount(call: SyntaxNode) -> tuple[str, bool]:
    prefixes = []
    open_prefix = False
    parent = call.parent
    while parent is not None:
        if parent.type in _CALLS and _function(parent).lower() in ("group", "route", "scope", "nest"):
            args = _arguments(parent)
            if len(args) > 1 and any(a.type in _CALLBACKS and a.start_byte <= call.start_byte < a.end_byte for a in args[1:]):
                if (prefix := _string(args[0])) is not None and prefix.startswith("/"):
                    prefixes.append(prefix.rstrip("/"))
                else:
                    open_prefix = True
        parent = parent.parent
    return "".join(reversed(prefixes)), open_prefix


def _registration(calls: list[SyntaxNode], name: str, line: int, column: int | None) -> Iterator[tuple[str, str, str, bool]]:
    # Match the handler argument, then read an outer registration and any method selected on its result.
    argument = re.compile(rf"(?:^|[.:]){re.escape(name)}$")
    for call in calls:
        if not call.start_point.row <= line - 1 <= call.end_point.row:
            continue
        if column is not None and not call.start_point <= (line - 1, column) <= call.end_point:
            continue
        args = _arguments(call)
        if not args or not argument.search(_text(args[-1])):
            continue
        chain = list(_call_chain(call))
        for registration in chain:
            method = _function(registration).upper()
            if method not in _METHODS and method not in ("HANDLE", "HANDLEFUNC", "ROUTE"):
                continue
            values = _arguments(registration)
            path = _string(values[0]) if values else None
            if path is None and method in _METHODS and (receiver := registration.child_by_field_name("function")) is not None:
                path = next(
                    (
                        path
                        for node in _walk(receiver)
                        if node.type in _CALLS
                        and _function(node).lower() in ("combo", "route")
                        and (args := _arguments(node))
                        and (path := _string(args[0])) is not None
                    ),
                    None,
                )
            if path is None:
                continue
            specified, _, rest = path.partition(" ")
            if specified in _METHODS:
                method, path = specified, rest
            if not path.startswith("/") or "//" in path:
                continue
            prefix, open_prefix = _mount(registration)
            if method in _METHODS:
                yield method, path, prefix + path, open_prefix
                break
            chosen = {_function(c).upper() for c in chain if _function(c).upper() in _METHODS}
            for c in chain:
                if _function(c).lower() == "methods":
                    chosen.update(s for value in _arguments(c) if (s := _string(value)) in _METHODS)
            for verb in chosen or {"ANY"}:
                yield verb, path, prefix + path, open_prefix
            break


def _routes(ix: Index, code: _Code) -> list[_Route]:
    routes = list(_endpoint_routes(ix))
    candidates = _mentioned_in(code.side, _REGISTRATIONS, _CLIENTS)
    for sid, target in ix.symbols.items():
        if sid in ix.routes:
            continue
        sites = {
            (owner.file_path, at[0], at[1] if len(at) > 1 else None)
            for edge in (*ix.incoming.get(sid, ()), *ix.other_in.get(sid, ()))
            if edge.type in {EdgeType.CALLS, EdgeType.REFERENCES}
            and (owner := ix.nodes.get(edge.source_id)) is not None
            and owner.file_path in candidates
            for at in places_of(edge.metadata)
            if at[0] and not ix.is_test(owner)
        }
        found = {
            route
            for file, line, column in sites
            for route in _registration(
                code.in_file(file), target.name, line, len(code.side.line(file, line)[:column].encode()) if column is not None else None
            )
        }
        if len({path for _, _, path, _ in found}) <= _MAX_POSSIBLE:
            for method, _, path, open_prefix in found:
                routes.append(_Route(method, _parts(path), sid, target.file_path, open_prefix=open_prefix))
    return list(dict.fromkeys(routes))


class _Markup(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.requests: list[tuple[int, str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if tag == "form":
            method = (values.get("method") or "GET").upper()
            if method in _METHODS:
                self.requests.append((self.getpos()[0], method, values.get("action") or ""))
        elif tag == "a" and (url := values.get("href")):
            self.requests.append((self.getpos()[0], "GET", url))


class _Requests:
    def __init__(self, routes: list[_Route], code: _Code, ix: Index) -> None:
        self.routes = routes
        self.table = RouteTable(routes)
        self.code = code
        self.ix = ix

    @cached_property
    def rendered(self) -> dict[str, set[_Route]]:
        files: dict[str, set[_Route]] = defaultdict(set)
        for route in self.routes:
            if route.method not in ("ANY", "GET"):
                continue
            handler = self.ix.symbols[route.handler]
            if (fn := self.code.definition(handler)) is None:
                continue
            for call, _ in _exchange(fn, _parameters(fn)[0]):
                for a in _arguments(call):
                    if (name := _string(a)) and not name.startswith("/") and "<" not in name:
                        files[str(PurePosixPath(name).with_suffix(""))].add(route)
        return files

    def matches(self, file: str, method: str, url: str) -> tuple[list[_Route], bool]:
        if named := _NAMED.search(url):
            return _by_name(self.routes, method, named[1]), False
        if not url:
            stem = str(PurePosixPath(file).with_suffix(""))
            pages = {r for name, routes in self.rendered.items() if stem == name or stem.endswith("/" + name) for r in routes}
            return list(dict.fromkeys(r for page in pages for r in self.table.best(method, page.parts))), len(pages) > 1
        path = _SUBSTITUTION.sub(ANY, url)
        if path.startswith(ANY + "/"):
            return self.table.best_ends(method, path_parts(path[len(ANY) :])), True
        if path.startswith("/") and not path.startswith("//"):
            return self.table.best(method, path_parts(path)), ANY in path
        return [], False

    def requests(self, file: str, markup_file: bool, client_file: bool) -> Iterator[tuple[int, str, str]]:
        if markup_file:
            markup = _Markup()
            markup.feed(self.code.side.source(file).decode(errors="replace"))
            yield from markup.requests
        if client_file:
            for call in self.code.in_file(file):
                name = _function(call).upper()
                args = _arguments(call)
                function = _text(call.child_by_field_name("function"))
                if name in _METHODS and args and re.search(r"\b(?:https?|requests|client)\w*[.:]", function, re.I):
                    if path := _string(args[0]):
                        yield call.start_point.row + 1, name, path


def places(ctx: Context, _links: Around) -> Iterator[Place]:
    new, old = _Code(ctx.head), _Code(ctx.base)
    changed = {
        sid
        for sid in ctx.modified_ids
        if sid in ctx.hix.symbols
        and sid in ctx.bix.symbols
        and (before := _contract(old, ctx.bix.symbols[sid])) is not None
        and (after := _contract(new, ctx.hix.symbols[sid])) is not None
        and after.changed_from(before)
    }
    if not changed or not (routes := _routes(ctx.hix, new)) or changed.isdisjoint(r.handler for r in routes):
        return
    requests = _Requests(routes, new, ctx.hix)
    known = {
        (sid, owner.file_path, at[0])
        for sid in changed
        for edge in (*ctx.hix.incoming.get(sid, ()), *ctx.hix.other_in.get(sid, ()))
        if edge.type in {EdgeType.CALLS, EdgeType.CALLS_ENDPOINT} and (owner := ctx.hix.nodes.get(edge.source_id)) is not None
        for at in places_of(edge.metadata)
    }
    markup = _mentioned_in(ctx.head, _MARKUP)
    clients = _mentioned_in(ctx.head, _CLIENT_CALL, _CLIENTS)
    for file in sorted(markup | clients):
        for line, method, url in requests.requests(file, file in markup, file in clients):
            matches, uncertain = requests.matches(file, method, url)
            linked = [r for r in matches if r.handler in changed]
            for handler in sorted({r.handler for r in linked}):
                if (handler, file, line) in known:
                    continue
                described = one_line(f"{method} {url or 'this page'}")
                may = uncertain or len({r.handler for r in matches}) > 1 or any(r.open_prefix for r in linked)
                what = f"{described} {'may reach' if may else 'reaches'} a handler whose HTTP contract changed"
                yield Place(file, (line,), what, 2, handler, unread.RELIES, claims=what)
