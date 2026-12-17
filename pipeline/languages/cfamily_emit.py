"""The definitions of one parsed C or C++ file, as graph nodes.

The preprocessor. Code-intel reads files, not translation units, so it walks every ``#if`` branch. An item under a
condition records it in ``metadata["cfg"]`` (a header's include guard is not a condition), and the same name defined in
two branches gets two nodes, the second with a ``#line`` suffix, as Rust's cfg twins do. ``__cplusplus`` is decided by
the file's own language: that branch is always compiled, or never.

Names. C has one namespace for functions and globals: a C symbol's qualified name is its name, and a struct, union or
enum tag's node id says which (``struct line``). C++ names carry their namespaces and classes (``shop::Cart::size``).
An out-of-line definition ``void Cart::size() {}`` is a method of ``Cart`` when the repository defines a class of that
name, else a function in namespace ``Cart``: the syntax alone cannot tell, so `collect_classes` reads every C++ file
before any symbol is emitted.

C symbols carry ``calls_traced: True`` and ``dead_code_roots: False``; once the calls are traced, cfamily_roots.py lifts
the second from functions, with their roots and the uses that are not calls (a callback in a table), so dead code judges
C functions and nothing else. C++ symbols still carry ``calls_traced: False``: their roots (virtual methods,
constructors, templates) are not modelled yet, so dead code and communities skip them.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Edge, Node
from pipeline.languages.cfamily_text import (
    better_namespace,
    blank,
    cplusplus_test,
    guard_macro,
    namespace_at,
    overrun_end,
    text_namespaces,
)
from pipeline.languages.engine import text

_SOURCE_CAP = 4000
# what dead code and communities may read from a symbol, per language (decision 0060; cfamily_roots.py)
_TRACED: dict[str, dict[str, bool]] = {"c": {"calls_traced": True, "dead_code_roots": False}, "cpp": {"calls_traced": False}}
_DEFERRED = "\0deferred"  # parent_id of an out-of-line member: its DEFINES edge is added once its class is known

# declarator wrappers around a declared name, outermost first in the tree
_WRAPPERS = frozenset(
    {
        "pointer_declarator",
        "parenthesized_declarator",
        "array_declarator",
        "attributed_declarator",
        "function_declarator",
        "init_declarator",
        "reference_declarator",
    }
)
_TRANSPARENT = frozenset({"parenthesized_declarator", "init_declarator", "attributed_declarator"})
_NAMES = frozenset(
    {
        "identifier",
        "field_identifier",
        "type_identifier",
        "qualified_identifier",
        "destructor_name",
        "operator_name",
        "template_function",
        "operator_cast",
        "primitive_type",
    }
)
PP_CONDITIONALS = frozenset({"preproc_if", "preproc_ifdef", "preproc_elif", "preproc_elifdef", "preproc_else"})
RECORDS = {"struct_specifier": "struct", "union_specifier": "union", "class_specifier": "class"}
_RECORD_TYPES = frozenset({*RECORDS, "enum_specifier"})
_MACROS = frozenset({"preproc_def", "preproc_function_def"})
_FUNCTION_WORDS = ("static", "inline", "virtual")  # specifiers a function's metadata records, in this order
_ALL_CAPS = re.compile(r"[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)*_?")
_IDENTIFIER = re.compile(r"[A-Za-z_]\w*")
_DEFINE_HEAD = re.compile(r"#[ \t]*define[ \t]+([A-Za-z_]\w*)(\([^)]*\))?")


@dataclass
class Scope:
    """Where an item sits: its namespaces, enclosing classes, `#if` conditions, access and template-ness."""

    namespace: tuple[str, ...] = ()  # enclosing C++ namespaces
    owner: tuple[str, ...] = ()  # enclosing classes, innermost last
    owner_id: str = ""  # node id of the innermost enclosing class
    gates: tuple[str, ...] = ()  # preprocessor conditions
    access: str = ""  # C++ member access in force
    template: bool = False

    def with_(self, **kw: Any) -> Scope:
        """A copy with the given fields changed."""
        return Scope(**{**self.__dict__, **kw})

    def gated(self, cond: str | None) -> Scope:
        """This scope inside a branch whose condition is ``cond`` (None: unconditional)."""
        return self.with_(gates=(*self.gates, cond)) if cond else self


@dataclass
class ParsedFile:
    """One file as the emitter reads it."""

    path: str  # graph path (mount included)
    rel: str
    language: str
    source: bytes  # what the grammar parsed: the file with macros rewritten in place (cfamily_macros)
    tree: Any  # tree_sitter.Tree
    file_id: str
    is_test: bool
    original: bytes = b""  # the file as written: a node's source text (byte offsets are the same)
    guard: int | None = None  # start byte of the include-guard block
    guard_name: str = ""  # its macro
    guard_line: int = -1  # the 0-based line of the guard's own #define


@dataclass
class _Pending:
    """An out-of-line C++ member (`void Cart::size() {}`) whose class node is linked once every file is emitted."""

    node_id: str
    owner_qual: str
    file_id: str


@dataclass
class ClassIndex:
    """The C++ classes of the repository, known before any file is emitted, and the members waiting for them."""

    classes: set[str] = field(default_factory=set)  # qualified names of every C++ class/struct/union with a body
    class_names: set[str] = field(default_factory=set)  # their last segments
    class_ids: dict[str, str] = field(default_factory=dict)  # qualified name -> node id (first definition)
    pending: list[_Pending] = field(default_factory=list)

    def link_pending(self, graph) -> None:
        """DEFINES to each out-of-line member from its class when the repository defines it, else from its file."""
        for p in self.pending:
            graph.add_edge(Edge(source_id=self.class_ids.get(p.owner_qual, p.file_id), target_id=p.node_id, type=EdgeType.DEFINES))


class Emitter:
    """Walks one file's tree and adds its definitions to the graph and the symbol table."""

    def __init__(self, graph, symtab, f: ParsedFile, classes: ClassIndex, parse: Callable[[bytes], Any] | None = None) -> None:
        self.graph, self.symtab, self.f, self.classes = graph, symtab, f, classes
        self.parse = parse  # the grammar, to read a stretch an overrun body swallowed
        self.src = f.source
        self.seen: set[str] = set()
        self.cpp = f.language == "cpp"
        self.ns_spans = text_namespaces(f.source) if self.cpp else []

    def t(self, node) -> str:
        """The text of a tree node, in the parsed source."""
        return text(node, self.src)

    def _text_of(self, node) -> str | None:
        return self.t(node) if node is not None else None

    # -- names -----------------------------------------------------------------------------------------------------
    def _simple(self, n) -> str:
        if n.type in ("template_type", "template_function"):
            name = n.child_by_field_name("name")
            return self.t(name) if name is not None else self.t(n)
        if n.type == "operator_name":
            return re.sub(r"\s+", "", self.t(n))
        if n.type == "operator_cast":  # `operator const T*() const`: the name is `operator const T*`
            fn = _first_descendant(n, "abstract_function_declarator")
            return _squash(self.t(n)[: fn.start_byte - n.start_byte] if fn is not None else self.t(n))
        return self.t(n)

    def _parts(self, n) -> list[str]:
        """``a::B<int>::c`` -> [a, B, c]; a leading ``::`` drops out."""
        if n.type == "qualified_identifier":
            scope, name = n.child_by_field_name("scope"), n.child_by_field_name("name")
            head = [self._simple(scope)] if scope is not None else []
            return head + (self._parts(name) if name is not None else [])
        return [self._simple(n)]

    def _qual(self, scope: Scope, parts: list[str]) -> str:
        return "::".join((*scope.namespace, *scope.owner, *parts))

    def _doc(self, decl) -> str | None:
        """The comments right above a definition, without their markers."""
        out = []
        sib, line = decl.prev_sibling, decl.start_point[0]
        while sib is not None and sib.type == "comment" and sib.end_point[0] >= line - 1:
            out.append(_comment_text(self.t(sib)))
            line, sib = sib.start_point[0], sib.prev_sibling
        out.reverse()
        return "\n".join(x for x in out if x) or None

    # -- nodes -----------------------------------------------------------------------------------------------------
    def add(
        self,
        *,
        kind: NodeKind,
        name: str,
        qual: str,
        decl,
        scope: Scope,
        meta: dict,
        parent_id: str = "",
        params: str | None = None,
        symbol: str | None = None,
    ) -> Node:
        """Add one definition, with DEFINES from ``parent_id`` (default: the enclosing class, else the file)."""
        node_id, qual = self._unique_id(symbol or qual, kind, qual, decl)
        node = Node(
            id=node_id,
            name=name,
            kind=kind,
            file_path=self.f.path,
            start_line=decl.start_point[0] + 1,
            end_line=_end_line(decl),
            docstring=self._doc(decl),
            qualified_name=qual,
            parameters=params,
            is_test=self.f.is_test,
            source=text(decl, self.f.original or self.src)[:_SOURCE_CAP],
            metadata=self._metadata(scope, meta),
        )
        self.graph.add_node(node)
        if parent_id != _DEFERRED:
            self.graph.add_edge(Edge(source_id=parent_id or scope.owner_id or self.f.file_id, target_id=node_id, type=EdgeType.DEFINES))
        self.symtab.add(node)
        return node

    def _unique_id(self, symbol: str, kind: NodeKind, qual: str, decl) -> tuple[str, str]:
        """The node id and qualified name; a second definition in the file (#if twins, C++ overloads, template
        specialisations) carries its line."""
        node_id = f"{self.f.path}:{symbol}:{kind}"
        if node_id in self.seen:
            line = decl.start_point[0] + 1
            node_id, qual = f"{self.f.path}:{symbol}#{line}:{kind}", f"{qual}#{line}"
        self.seen.add(node_id)
        return node_id, qual

    def _metadata(self, scope: Scope, meta: dict) -> dict:
        out = {"language": self.f.language, **_TRACED[self.f.language], **meta}
        if scope.gates:
            out["cfg"] = list(scope.gates)
        if scope.template:
            out["template"] = True
        return out

    def _member_meta(self, scope: Scope) -> dict:
        return {"access": scope.access} if scope.owner and scope.access else {}

    def _add_out_of_line(self, kind: NodeKind, name: str, owner: str, decl, scope: Scope, meta: dict, params: str | None = None) -> Node:
        """`void Cart::size() {}`, `int Cart::count = 0;`: a member of ``owner``, linked to it once every file is read."""
        added = self.add(
            kind=kind,
            name=name,
            qual=f"{owner}::{name}",
            decl=decl,
            scope=scope,
            meta={**meta, "out_of_line": True},
            parent_id=_DEFERRED,
            params=params,
        )
        self.classes.pending.append(_Pending(added.id, owner, self.f.file_id))
        return added

    def _owner_of(self, namespace: tuple[str, ...], scope_parts: list[str]) -> str | None:
        """The class an out-of-line `A::B::f` belongs to, looked up from the innermost namespace outwards."""
        for k in range(len(namespace), -1, -1):
            cand = "::".join((*namespace[:k], *scope_parts))
            if cand in self.classes.classes:
                return cand
        # the class is known by name but under namespaces the walk cannot see (a macro opens them, as fmt does)
        return "::".join((*namespace, *scope_parts)) if scope_parts[-1] in self.classes.class_names else None

    # -- walk ------------------------------------------------------------------------------------------------------
    def walk(self, container, scope: Scope) -> None:
        """Emit every item under ``container``."""
        for child in container.named_children:
            self.item(child, scope)

    def item(self, child, scope: Scope) -> None:
        """Emit one item: a definition, or a construct that holds some (namespace, conditional, template ...)."""
        if child.type in PP_CONDITIONALS:
            self._preproc(child, scope)
            return
        handler = _HANDLERS.get(child.type)
        if handler is not None:
            handler(self, child, self._in_text_namespace(child, scope))

    def _in_text_namespace(self, child, scope: Scope) -> Scope:
        """The scope with the namespace the text puts ``child`` in, when the tree lost one (see `text_namespaces`)."""
        if not self.ns_spans or scope.owner:
            return scope
        ns = better_namespace(scope.namespace, namespace_at(self.ns_spans, child.start_byte))
        return scope if ns == scope.namespace else scope.with_(namespace=ns)

    def _namespace(self, node, scope: Scope) -> None:
        # `namespace a::b {` (C++17) adds two segments; an inline namespace (`inline namespace v12`) adds none: lookup
        # sees through it, and users write `fmt::format`, not `fmt::v12::format`
        name, body = node.child_by_field_name("name"), node.child_by_field_name("body")
        inline = any(c.type == "inline" for c in node.children)
        parts = self._parts(name) if name is not None and not inline else []
        if body is not None:
            self.walk(body, scope.with_(namespace=(*scope.namespace, *parts)))

    def _linkage(self, node, scope: Scope) -> None:
        body = node.child_by_field_name("body")
        if body is not None and body.type == "declaration_list":
            self.walk(body, scope)
        elif body is not None:
            self.item(body, scope)

    def _template(self, node, scope: Scope) -> None:
        for c in node.named_children:
            if c.type != "template_parameter_list":
                self.item(c, scope.with_(template=True))

    def _friend(self, node, scope: Scope) -> None:
        """A friend function defined in a class body is a function of the enclosing namespace."""
        for c in node.named_children:
            if c.type == "function_definition":
                self._function(c, Scope(namespace=scope.namespace, gates=scope.gates))

    def _alias(self, node, scope: Scope) -> None:
        name = node.child_by_field_name("name")
        if name is not None:
            n = self.t(name)
            self.add(kind=NodeKind.TYPE_ALIAS, name=n, qual=self._qual(scope, [n]), decl=node, scope=scope, meta=self._member_meta(scope))

    # -- the preprocessor ----------------------------------------------------------------------------------------------
    def _condition(self, node, prev: str | None) -> str | None:
        """A branch's condition; an `#else` negates the one before it."""
        if node.type == "preproc_else":
            return f"!({prev})" if prev else None
        if node.type in ("preproc_ifdef", "preproc_elifdef"):
            name = node.child_by_field_name("name")
            neg = node.children and node.children[0].type in ("#ifndef", "#elifndef")
            return f"{'!' if neg else ''}defined({self.t(name)})" if name is not None else None
        cond = node.child_by_field_name("condition")
        return _squash(self.t(cond)) if cond is not None else None

    def _preproc(self, node, scope: Scope, prev: str | None = None) -> None:
        cond = self._condition(node, prev)
        body = self._body(node)
        if self._is_include_guard(node):
            self.f.guard = node.start_byte
            self._branch(node, body, scope, scope, cond)
        elif cond and (test := cplusplus_test(cond)) is not None:
            # `__cplusplus` is defined exactly when the file is read as C++: the branch is always compiled, or never
            # (C++ code a C compiler never reads, `using namespace std;`; an `extern "C"` block is read either way)
            compiled = test == self.cpp or any(c.type == "linkage_specification" for c in body)
            self._branch(node, body if compiled else [], scope, scope, cond)
        else:
            self._branch(node, body, scope, scope.gated(cond), cond)

    def _branch(self, node, body: list, scope: Scope, inner: Scope, cond: str | None) -> None:
        """Emit a branch's items in ``inner``, then the branches after it."""
        for c in body:
            self.item(c, inner)
        alt = node.child_by_field_name("alternative")
        if alt is not None:
            self._preproc(alt, scope, cond)

    def _is_include_guard(self, node) -> bool:
        """`#ifndef X_H` / `#if !defined(X_H)` whose first item is `#define X_H`, as the file's first item: an include
        guard, not a condition. Further down, the same shape gives a macro a default value (`#ifndef MAXCAP` /
        `#define MAXCAP 32`), and that macro is a symbol."""
        if self.f.guard is not None or node.type not in ("preproc_ifdef", "preproc_if") or not _is_first_item(node):
            return False
        macro = guard_macro((self._condition(node, None) or "").encode())
        define = self._first_define(node) if macro is not None else None
        if define is None or self.t(define.child_by_field_name("name")).encode() != macro:
            return False
        self.f.guard_name, self.f.guard_line = self.t(define.child_by_field_name("name")), define.start_point[0]
        return True

    def _first_define(self, node):
        """The first item of a conditional when it is a `#define` with a name, else None."""
        first = next((c for c in self._body(node) if c.type != "comment"), None)
        if first is None or first.type != "preproc_def" or first.child_by_field_name("name") is None:
            return None
        return first

    @staticmethod
    def _body(node) -> list:
        """A conditional's items, without its condition, its name and the branches after it."""
        fields = ("condition", "name", "alternative")
        skip = {c.id for c in (node.child_by_field_name(f) for f in fields) if c is not None}
        return [c for c in node.named_children if c.id not in skip]

    def _macro(self, node, scope: Scope) -> None:
        # the name and parameters come from the directive's text: a comment before a line continuation in the body
        # (`x, /* save 'p' */ \`) breaks the grammar's parse of the whole #define, and its `name` field then points
        # at an identifier further down
        head = _DEFINE_HEAD.match(self.t(node))
        if head is None or (head.group(1) == self.f.guard_name and node.start_point[0] == self.f.guard_line):
            return  # not a definition, or the include guard's own #define
        name, params = head.group(1), head.group(2)
        self.add(
            kind=NodeKind.FUNCTION if params is not None else NodeKind.CONSTANT,
            name=name,
            qual=name,
            decl=node,
            scope=scope.with_(owner=(), owner_id=""),
            meta={"macro": True},
            params=params,
            symbol=f"{name}!",
        )

    def _inner_macros(self, node, scope: Scope) -> None:
        """A `#define` inside a function body (crc32c's `STEP1`) is a macro of the file like any other."""
        body = node.child_by_field_name("body")
        if body is None or b"define" not in self.src[body.start_byte : body.end_byte]:
            return
        stack = [(c, scope) for c in body.named_children]
        while stack:
            n, sc = stack.pop()
            if n.type in _MACROS:
                self._macro(n, sc)
            elif n.type in PP_CONDITIONALS:
                stack.extend(self._branches(n, sc, None))
            else:
                stack.extend((c, sc) for c in n.named_children)

    def _branches(self, node, scope: Scope, prev: str | None) -> list:
        """The children of a conditional inside a function body, each with its branch's condition."""
        cond = self._condition(node, prev)
        out = [(c, scope.gated(cond)) for c in self._body(node)]
        alt = node.child_by_field_name("alternative")
        return out + (self._branches(alt, scope, cond) if alt is not None else [])

    # -- functions -----------------------------------------------------------------------------------------------------
    def _function(self, node, scope: Scope) -> None:
        added = self._function_node(node, scope)
        if added is not None and not scope.owner:
            self._recover_overrun(node, added, scope)

    def _function_node(self, node, scope: Scope) -> Node | None:
        decl = node.child_by_field_name("declarator")
        core, _ = _core(decl) if decl is not None else (None, None)
        if core is None:
            return None
        parts = self._parts(core)
        params = _parameters(decl, core)
        self._inner_macros(node, scope)
        made = self._macro_made(node, parts[-1], params) if not scope.owner and len(parts) == 1 else None
        if made == "":
            return None  # `FMT_CATCH(...) {}` that error recovery left at the top: a macro statement, not a definition
        if made is not None:
            qual = self._qual(scope, [made]) if self.cpp else made
            return self.add(
                kind=NodeKind.FUNCTION,
                name=made,
                qual=qual,
                decl=node,
                scope=scope,
                meta={"macro_made": parts[-1]},
                params=self._text_of(params),
            )
        return self._function_symbol(node, scope, parts, self._text_of(params))

    def _function_symbol(self, node, scope: Scope, parts: list[str], params: str | None) -> Node:
        """A C function; a C++ function, method in its class body, or out-of-line method of a class the repository
        defines."""
        words = {self.t(c) for c in node.children if c.type in ("storage_class_specifier", "virtual", "type_qualifier")}
        meta = {w: True for w in _FUNCTION_WORDS if w in words}
        name = parts[-1]
        if not self.cpp:
            meta["exported"] = "static" not in words
            return self.add(kind=NodeKind.FUNCTION, name=name, qual=name, decl=node, scope=scope, meta=meta, params=params)
        if scope.owner:  # defined in the class body
            meta = {**meta, **self._member_meta(scope)}
            return self.add(
                kind=NodeKind.METHOD, name=name, qual=self._qual(scope, parts), decl=node, scope=scope, meta=meta, params=params
            )
        owner = self._owner_of(scope.namespace, parts[:-1]) if len(parts) > 1 else None
        if owner is not None:
            return self._add_out_of_line(NodeKind.METHOD, name, owner, node, scope, meta, params)
        return self.add(kind=NodeKind.FUNCTION, name=name, qual=self._qual(scope, parts), decl=node, scope=scope, meta=meta, params=params)

    def _macro_made(self, node, name: str, params) -> str | None:
        """`TEST(Suite, Name) { .. }` at file or namespace scope: a macro call before a body, which the grammar reads as
        a function `TEST` with no return type. The macro makes the definition (googletest's `Suite_Name_Test`); it is
        named by its arguments, `Suite.Name`, as the test framework reports it. Returns that name; "" for a macro
        call with other arguments (`FMT_CATCH(...) {}`), which has none; None when the definition is not a macro call
        (a constructor has no return type either, so a class body and `X::X` are never asked)."""
        if node.child_by_field_name("type") is not None or params is None or not _ALL_CAPS.fullmatch(name):
            return None
        args = [self.t(c).strip() for c in params.named_children]
        return ".".join(args) if args and all(_IDENTIFIER.fullmatch(a) for a in args) else ""

    def _recover_overrun(self, node, added: Node, scope: Scope) -> None:
        """A body the grammar could not read (`f(LUA_QL("=") " or ")`, a macro it cannot expand) can run past its own
        closing brace and swallow the definitions after it, sometimes a thousand lines. Where `overrun_end` finds the
        body's real end, the function ends there and the swallowed stretch is parsed again on its own (the text
        before it blanked, so offsets stay the same). Never inside a class body, whose scope a fresh parse would
        lose."""
        body = node.child_by_field_name("body")
        if body is None or not body.has_error or self.parse is None:
            return
        end = overrun_end(self.src, body.start_byte, body.end_byte)
        if end is None:
            return
        added.end_line = self.src.count(b"\n", 0, end) + 1
        tail = self.parse(blank(self.src[:end]) + self.src[end:])
        for c in tail.root_node.named_children:
            if end <= c.start_byte < body.end_byte:
                self.item(c, scope)

    # -- declarations: globals, static members, pure virtuals; prototypes are skipped ----------------------------------
    def _declaration(self, node, scope: Scope) -> None:
        self._nested_records(node, scope)
        words = {self.t(c) for c in node.children if c.type in ("storage_class_specifier", "type_qualifier")}
        if "typedef" not in words:
            for d in node.children_by_field_name("declarator"):
                self._declarator(node, d, words, scope)

    def _nested_records(self, node, scope: Scope) -> None:
        for c in node.named_children:
            if c.type in _RECORD_TYPES:
                self._record(c, scope)

    def _declarator(self, node, d, words: set[str], scope: Scope) -> None:
        core, nearest = _core(d)
        if core is None:
            return
        if nearest is not None and nearest.type == "function_declarator":
            if self._is_pure_virtual(node, scope):
                self._pure_virtual(node, d, core, scope)
            return  # a prototype or a method declaration: the definition is elsewhere
        if self._defines_variable(node, d, words, scope):
            self._variable(node, core, words, scope)

    def _is_pure_virtual(self, node, scope: Scope) -> bool:
        default = node.child_by_field_name("default_value")
        return bool(scope.owner) and self.cpp and default is not None and self.t(default) == "0"

    @staticmethod
    def _defines_variable(node, d, words: set[str], scope: Scope) -> bool:
        """In a class, a static data member with its value is a symbol and an instance field is not (as Rust fields
        are not); elsewhere an `extern` declaration without a value is defined in some other file."""
        has_value = d.type == "init_declarator" or node.child_by_field_name("default_value") is not None
        if scope.owner:
            return "static" in words and (has_value or "constexpr" in words or "inline" in words)
        return "extern" not in words or has_value

    def _variable(self, node, core, words: set[str], scope: Scope) -> None:
        parts = self._parts(core)
        name = parts[-1]
        meta: dict = {"variable": True}
        if words & {"const", "constexpr"}:
            meta["const"] = True
        if "static" in words:
            meta["static"] = True
        if not self.cpp:
            self.add(kind=NodeKind.CONSTANT, name=name, qual=name, decl=node, scope=scope, meta={**meta, "exported": "static" not in words})
            return
        owner = self._owner_of(scope.namespace, parts[:-1]) if len(parts) > 1 and not scope.owner else None
        if owner is not None:  # `int Cart::count = 0;`: the definition of a static member
            self._add_out_of_line(NodeKind.CONSTANT, name, owner, node, scope, meta)
            return
        meta = {**meta, **self._member_meta(scope)}
        self.add(kind=NodeKind.CONSTANT, name=name, qual=self._qual(scope, parts), decl=node, scope=scope, meta=meta)

    def _pure_virtual(self, node, d, core, scope: Scope) -> None:
        """`virtual R f(..) = 0;`: an interface's method. Nothing else defines it, so the declaration is the symbol."""
        parts = self._parts(core)
        fdecl = _fn_declarator(d)
        params = fdecl.child_by_field_name("parameters") if fdecl is not None else None
        meta = {"virtual": True, "abstract": True, **self._member_meta(scope)}
        self.add(
            kind=NodeKind.METHOD,
            name=parts[-1],
            qual=self._qual(scope, parts),
            decl=node,
            scope=scope,
            meta=meta,
            params=self._text_of(params),
        )

    # -- types ---------------------------------------------------------------------------------------------------------
    def _typedef(self, node, scope: Scope) -> None:
        ty = node.child_by_field_name("type")
        record = self._record(ty, scope) if ty is not None and ty.type in _RECORD_TYPES else None
        for name in self._declared_names(node):
            if record is not None and record.name == name:
                # `typedef struct X {..} X;` names one type twice, in one place: the record is the symbol, and it says
                # the plain name works too (SCIP and the compiler see one symbol, `X`)
                record.metadata = {**(record.metadata or {}), "typedef": True}
                record.docstring = record.docstring or self._doc(node)  # the comment sits before `typedef`
                continue
            qual = self._qual(scope, [name]) if self.cpp else name
            self.add(kind=NodeKind.TYPE_ALIAS, name=name, qual=qual, decl=node, scope=scope, meta=self._member_meta(scope))

    def _declared_names(self, node) -> list[str]:
        """The names a declaration declares, in order (`typedef struct x X, *XP;` -> X, XP)."""
        cores = (_core(d)[0] for d in node.children_by_field_name("declarator"))
        return [self._parts(core)[-1] for core in cores if core is not None]

    def _record(self, node, scope: Scope) -> Node | None:
        body, name = node.child_by_field_name("body"), node.child_by_field_name("name")
        if body is None or name is None or not self.t(name).strip():
            return None  # a forward declaration, a use, or an anonymous type (named by its typedef, if any)
        if not self.cpp:
            return self._c_record(node, body, self._parts(name)[-1], scope)
        return self._cpp_record(node, body, self._parts(name), scope)

    def _c_record(self, node, body, name: str, scope: Scope) -> Node:
        """C: struct tags live in one namespace, nested definitions included."""
        kind, meta = _record_kind(node)
        symbol = f"{RECORDS.get(node.type, 'enum')} {name}"
        added = self.add(kind=kind, name=name, qual=name, decl=node, scope=scope.with_(owner=(), owner_id=""), meta=meta, symbol=symbol)
        if kind == NodeKind.CLASS:
            for c in body.named_children:
                if c.type == "field_declaration":
                    self._nested_records(c, scope)
        return added

    def _cpp_record(self, node, body, parts: list[str], scope: Scope) -> Node:
        kind, meta = _record_kind(node)
        qual = self._qual(scope, parts)
        added = self.add(kind=kind, name=parts[-1], qual=qual, decl=node, scope=scope, meta={**meta, **self._member_meta(scope)})
        self.classes.class_ids.setdefault(qual, added.id)
        if kind == NodeKind.CLASS:
            access = "private" if node.type == "class_specifier" else "public"
            self._class_body(body, scope.with_(owner=(*scope.owner, *parts), owner_id=added.id, access=access, template=False))
        return added

    def _class_body(self, body, inner: Scope) -> None:
        for c in body.named_children:
            if c.type == "access_specifier":
                inner = inner.with_(access=self.t(c).strip())
            else:
                self.item(c, inner)


# node type -> what the emitter does with it; anything else (an expression statement, an access label) holds no
# definition
_HANDLERS: dict[str, Callable[[Emitter, Any, Scope], object]] = {
    "function_definition": Emitter._function,
    "declaration": Emitter._declaration,
    "field_declaration": Emitter._declaration,
    "type_definition": Emitter._typedef,
    **dict.fromkeys(_RECORD_TYPES, Emitter._record),
    "alias_declaration": Emitter._alias,
    **dict.fromkeys(_MACROS, Emitter._macro),
    "namespace_definition": Emitter._namespace,
    "linkage_specification": Emitter._linkage,
    "template_declaration": Emitter._template,
    "friend_declaration": Emitter._friend,
    "ERROR": Emitter.walk,  # best effort: definitions inside a span the grammar could not read
    "declaration_list": Emitter.walk,
}


def _core(decl):
    """The declared name node under a declarator chain, and the wrapper nearest to it that is not a parenthesis
    (``function_declarator`` there makes a function: ``int *f(void)``; ``void (*fp)(int)`` is a pointer)."""
    n, nearest = decl, None
    while n is not None and n.type in _WRAPPERS:
        if n.type not in _TRANSPARENT:
            nearest = n
        inner = n.child_by_field_name("declarator")
        n = inner if inner is not None else next((c for c in n.named_children if c.type in _WRAPPERS or c.type in _NAMES), None)
    return (n if n is not None and n.type in _NAMES else None), nearest


def _fn_declarator(decl):
    """The function declarator nearest to the name: it holds the function's own parameters (outer ones belong to a
    returned function pointer, as in `void (*signal(int, void (*)(int)))(int)`)."""
    n, found = decl, None
    while n is not None and n.type in _WRAPPERS:
        if n.type == "function_declarator":
            found = n
        n = n.child_by_field_name("declarator")
    return found


def _parameters(decl, core):
    """A function's parameter list; a conversion operator's sits in its cast (`operator bool() const`)."""
    fdecl = _fn_declarator(decl)
    if fdecl is None and core.type == "operator_cast":
        fdecl = _first_descendant(core, "abstract_function_declarator")
    return fdecl.child_by_field_name("parameters") if fdecl is not None else None


def _record_kind(node) -> tuple[NodeKind, dict]:
    if node.type != "enum_specifier":
        return NodeKind.CLASS, {"kind": RECORDS[node.type]}
    return NodeKind.ENUM, ({"scoped": True} if any(c.type in ("class", "struct") for c in node.children) else {})


def _is_first_item(node) -> bool:
    """Whether ``node`` is the first item of its file, comments aside."""
    parent = node.parent
    if parent is None or parent.type != "translation_unit":
        return False
    first = next((c for c in parent.named_children if c.type != "comment"), None)
    return first is not None and first.id == node.id


def _end_line(decl) -> int:
    """The 1-based last line; a preprocessor line's node ends at column 0 of the next line, which is not its own."""
    (row, col), start = decl.end_point, decl.start_point[0]
    return row + (1 if col > 0 or row == start else 0)


def _comment_text(comment: str) -> str:
    if comment.startswith("/*"):
        return "\n".join(ln.strip().lstrip("*").strip() for ln in comment[2:-2].splitlines()).strip()
    return comment.lstrip("/").strip()


def _first_descendant(node, kind: str):
    stack = [node]
    while stack:
        n = stack.pop(0)
        if n.type == kind:
            return n
        stack.extend(n.children)
    return None


def _squash(s: str) -> str:
    return " ".join(s.split())


def collect_classes(f: ParsedFile, classes: ClassIndex) -> None:
    """Qualified names of every C++ record with a body, before any symbol is emitted (see `Emitter._owner_of`)."""
    _ClassScan(f.source, classes).visit(f.tree.root_node, ())


_CLASS_SCAN_INTO = frozenset(
    {"template_declaration", "linkage_specification", "declaration_list", "declaration", "field_declaration", "type_definition", "ERROR"}
    | PP_CONDITIONALS
)


class _ClassScan:
    def __init__(self, src: bytes, classes: ClassIndex) -> None:
        self.src, self.classes = src, classes
        self.spans = text_namespaces(src)

    def visit(self, n, ns: tuple[str, ...]) -> None:
        """Record the records under ``n``, which sits in namespace ``ns``."""
        for c in n.named_children:
            if c.type not in PP_CONDITIONALS and self.spans:
                ns = better_namespace(ns, namespace_at(self.spans, c.start_byte))
            if c.type == "namespace_definition":
                self._namespace(c, ns)
            elif c.type in RECORDS and c.child_by_field_name("body") is not None and c.child_by_field_name("name"):
                self._record(c, ns)
            elif c.type in _CLASS_SCAN_INTO:
                self.visit(c, ns)

    def _namespace(self, c, ns: tuple[str, ...]) -> None:
        name, body = c.child_by_field_name("name"), c.child_by_field_name("body")
        inline = any(x.type == "inline" for x in c.children)
        parts = tuple(re.split(r"\s*::\s*", text(name, self.src))) if name is not None and not inline else ()
        if body is not None:
            self.visit(body, ns + parts)

    def _record(self, c, ns: tuple[str, ...]) -> None:
        name = c.child_by_field_name("name")
        n_ = name.child_by_field_name("name") if name.type == "template_type" else name
        parts = tuple(re.sub(r"<.*", "", p) for p in re.split(r"\s*::\s*", text(n_ or name, self.src)) if p)
        self.classes.classes.add("::".join(ns + parts))
        self.classes.class_names.add(parts[-1])
        self.visit(c.child_by_field_name("body"), ns + parts)
