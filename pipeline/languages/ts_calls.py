"""TS/JS calls inside function bodies, resolved through a per-file binding table and declared types.

Each call site (`f()`, `ns.f()`, `x.m()`, `this.#f.m()`, `super(...)`, `new C()`, `<Comp />`) is attributed to the
innermost graph symbol around it, or to the File node for top-level code, and resolved without a type checker:

- **binding table** per file: its top-level declarations; its imports with their local alias (default, named,
  `* as ns`, `require`); and its export table (`export {a as b}`, `export ... from`, `export * from`,
  `export * as ns from`, `export default Ident | wrapper(Ident)`). Exports are resolved the ES way: an explicit
  export beats `export *`, two stars that disagree bind nothing, and `default` never comes through a star.
- **scopes**: parameters, locals and nested declarations shadow module names, so a local callback is never linked
  to a same-named module function.
- **declared types**: annotations on parameters, locals and class fields (including constructor parameter
  properties and `this.x = new C()`), `new C()`, `x as C`, `x!`, function and method return annotations,
  `Array<C>` / `C[]` / `Set<C>` / `Map<K, C>` elements through `for...of`, indexing and the array-callback methods,
  `await` of `Promise<C>`, and inheritance through `extends`, each resolved in the declaring file.

Tiers: a declaration in the same file is same_file (1.0), one reached through an import is import_resolved (1.0),
and a method found from a receiver's type, an interface's members included, is receiver_method (0.8). There is no
name-only fallback: a call whose target cannot be decided has possible links (0.5) or none.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path
from typing import Any, Literal, NotRequired, TypedDict, overload

from tree_sitter import Node

from code_intel.constants import ASKED_OF_SETTINGS, GIVEN, LOADS, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, Place, in_order, places_of
from code_intel.models import Edge
from code_intel.models import Node as GraphNode
from pipeline.api_client_mapper import place_requests
from pipeline.languages import ts_builtins as builtin
from pipeline.languages.ts_dispatch import TAKES_PLACE, link_dispatch
from pipeline.languages.ts_field_uses import FieldUses, set_anew
from pipeline.languages.ts_given import Given
from pipeline.languages.ts_kept import given_to, is_svelte, kept, of_store, opened
from pipeline.languages.ts_loads import Loads
from pipeline.languages.ts_requests import Requests
from pipeline.overrides import OUTSIDE_BASES
from pipeline.source import read_source
from pipeline.ts_checks import REPEATS, Check, Use, checks_of, path_of
from pipeline.ts_components import Code
from pipeline.ts_flow import Flow, Held, Marks
from pipeline.ts_modules import below
from pipeline.ts_parser import is_hook_name
from pipeline.ts_parser import unwrap_expression as _unwrap
from pipeline.ts_recover import POSTFIX, marked, prefixed
from pipeline.ts_recover import called as _called
from pipeline.ts_scopes import CLASSES as _CLASSES
from pipeline.ts_scopes import DECLARATIONS as _DECLARATIONS
from pipeline.ts_scopes import FUNCTIONS as _FUNCTIONS
from pipeline.ts_scopes import NO_CALLS as _NO_CALLS
from pipeline.ts_scopes import block_names as _block_names
from pipeline.ts_scopes import names_bound_by
from pipeline.ts_scopes import parameters as _parameters
from pipeline.ts_scopes import pattern_names as _pattern_names
from pipeline.ts_scopes import var_names as _var_names
from pipeline.ts_shown import returned_by, shows_its_body

logger = logging.getLogger(__name__)

_REACT = frozenset({NodeKind.COMPONENT, NodeKind.HOOK})  # what may call a hook, by React's rules
_BASES = {"extends_clause": EdgeType.EXTENDS, "extends_type_clause": EdgeType.EXTENDS, "implements_clause": EdgeType.IMPLEMENTS}
_NAMES = frozenset({"identifier", "type_identifier", "member_expression", "nested_type_identifier"})
_CAN_BE_BASE = frozenset({NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.TYPE_ALIAS})
_TAKEN_NAMES = frozenset({"property_identifier", "shorthand_property_identifier_pattern"})
_NAMES_OF_CALLS = _TAKEN_NAMES | {"identifier", "shorthand_property_identifier", "super", "type_identifier"}
_READS = frozenset({"identifier", "shorthand_property_identifier"})
_CHECKED = _READS | {"member_expression"}  # what ``instanceof`` may have been asked of
_NAMED_KINDS = (f":{NodeKind.CLASS}", f":{NodeKind.ENUM}")  # as an id ends
# Where a name is bound or passed through, and in which field it is used nevertheless.
_BINDS = {
    "pair_pattern": "",
    "array_pattern": "",
    "rest_pattern": "",
    "export_specifier": "",
    "assignment_pattern": "right",
    "object_assignment_pattern": "right",
    "required_parameter": "value",
    "optional_parameter": "value",
    "function_expression": "",
    "class": "",
    "catch_clause": "",
}
_MEMBERS = frozenset({"member_expression", "subscript_expression"})
_ASSIGNS = frozenset({"assignment_expression", "augmented_assignment_expression"})
# What a pattern stands in that says what is taken apart.
_HANDS_OVER = frozenset(
    {"variable_declarator", "assignment_expression", "assignment_pattern", "for_in_statement", "required_parameter", "optional_parameter"}
)
_BLOCKS = frozenset({"statement_block", "switch_body", "for_statement", "for_in_statement", "catch_clause"})
_SPAN_KINDS = frozenset(
    {
        NodeKind.FUNCTION,
        NodeKind.METHOD,
        NodeKind.COMPONENT,
        NodeKind.HOOK,
        NodeKind.CLASS,
        NodeKind.CONSTANT,
    }
)
_UNNAMED = frozenset(
    {  # a function expression, and what may stand between it and the name that holds it
        "arrow_function",
        "function_expression",
        "generator_function",
        "parenthesized_expression",
        "as_expression",
        "satisfies_expression",
        "non_null_expression",
        "type_assertion",
    }
)
_GIVE_THIS = frozenset({"apply", "bind", "call"})  # Function's methods that say what ``this`` is
_CALLABLE = frozenset({NodeKind.FUNCTION, NodeKind.COMPONENT, NodeKind.HOOK, NodeKind.CONSTANT, NodeKind.CLASS})
# Name lookups prefer a value over a type of the same name (`const X` and `type X` may coexist).
_DECL_RANK = {
    NodeKind.FUNCTION: 0,
    NodeKind.COMPONENT: 0,
    NodeKind.HOOK: 0,
    NodeKind.CLASS: 1,
    NodeKind.CONSTANT: 2,
    NodeKind.ENUM: 3,
    NodeKind.INTERFACE: 4,
    NodeKind.TYPE_ALIAS: 5,
}
_UNKNOWN: tuple[Any, ...] = ("unknown",)
_OF_A_TYPE = frozenset({"class", "elem", "map", "promise"})  # all values of it have these members; the others stand for one thing
_NOTHING: tuple[Any, ...] = ("nothing",)  # of a variable before it is set, and of a value that only comes from itself: ``x = x.next``
_METHOD_SIGNATURES = frozenset({"method_signature", "abstract_method_signature"})
_TYPE_DECLARATIONS = _CLASSES | {"interface_declaration", "type_alias_declaration", "enum_declaration"}
_LITERAL_TYPES = {"string": "string", "template_string": "string", "number": "number", "true": "boolean", "false": "boolean"}
_MAX_DEPTH = 400
_MAX_CHAIN = 12
_MAX_ROUNDS = 6  # how often the types of values that need one another are found again
_MAX_OPEN = 60  # values that need one another, one inside the other


def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


class _Place(TypedDict):
    """Where a call or use stands. ``call_at``: its name, line from 1 and column from 0 in characters; not there where none is written."""

    call_line: int
    call_at: NotRequired[list[int]]


#: One use in the value of a module-level name: the symbol, or (file, name) that is none; how sure; where.
_Use = tuple[str | tuple[str, str], float, _Place]
#: Where a name is read, as it is found: the lines of a file that is not ASCII, and the row and column in bytes, both from 0.
_Read = tuple[list[bytes] | None, tuple[int, int]]


def _at(read: _Read) -> list[int]:
    """The place that the graph stores: line from 1, column from 0 in characters."""
    lines, (row, column) = read
    return [row + 1, column if lines is None else len(lines[row][:column].decode("utf-8", errors="replace"))]


@dataclass(eq=False)
class ClassInfo:
    module: Module
    name: str
    node_id: str | None
    methods: dict[str, str] = field(default_factory=dict)
    fields: dict[str, tuple[str, Any]] = field(default_factory=dict)  # name -> ("ann", type node) | ("expr", expr)
    returns: dict[str, Any] = field(default_factory=dict)  # method name -> return type annotation
    functions: dict[str, list[Any]] = field(default_factory=dict)  # method name -> its definitions and overloads
    typed: dict[str, Any] = field(default_factory=dict)  # field with a type and no function -> its declaration
    signatures: dict[str, tuple[Module, list[Any]] | None] = field(default_factory=dict)  # what such a field returns
    heritage: Any = None  # the `extends` value expression
    shape: bool = False  # an interface / object type: fields only
    parts: list[Node] = field(default_factory=list)  # the types an interface with several bases or an ``A & B`` is made of
    joined: bool = False  # ``A & B``: a member can come from any part, not from the first that has it
    body: Any = None  # a class's

    def declares(self, name: str) -> bool:
        return any(name in names for names in (self.methods, self.fields, self.returns, self.functions, self.typed))


@dataclass(eq=False)
class Module:
    path: str
    tree: Any
    source: bytes  # what the tree is of; the text of its root begins at the first word only, and every place counts from here
    typed: bool = True  # TypeScript, not JavaScript
    code: Code | None = None  # of a component file, whose tree is of the code in it
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)  # local -> (specifier, name | default | *)
    exports: dict[str, tuple] = field(default_factory=dict)  # name -> (local, n) | (from, spec, n) | (ns, spec)
    stars: list[str] = field(default_factory=list)
    has_esm: bool = False
    required: set[str] = field(default_factory=set)  # the names in ``imports`` that a ``require`` gives
    own_require: bool = False  # its ``require`` is a declaration of the file, not the module loader
    decls: dict[str, str] = field(default_factory=dict)  # top-level name -> graph node id
    classes: dict[str, ClassInfo] = field(default_factory=dict)
    variables: dict[str, tuple[Any, Any]] = field(default_factory=dict)  # top-level name -> (annotation, value)
    taken: dict[str, tuple[Any, Any]] = field(default_factory=dict)  # name -> the pattern and the value it is taken from
    returns: dict[str, Any] = field(default_factory=dict)  # top-level function name -> return annotation
    nested: dict[tuple[int | None, str], str] = field(default_factory=dict)  # (line, name) inside a function -> node id
    members: dict[tuple[int | None, str], str | None] = field(default_factory=dict)  # the same for a returned object's functions
    handed: dict[tuple[int | None, int], str] = field(default_factory=dict)  # (line, column) of a function that a call gets -> node id
    component: str = ""  # the symbol of a component file
    methods: dict[str, dict[str, str]] = field(default_factory=dict)  # qualified class name -> its methods' node ids
    functions: dict[str, list[Any]] = field(default_factory=dict)  # top-level function -> its definitions and overloads
    types: dict[str, Any] = field(default_factory=dict)  # interface or alias name -> its body or the type it stands for
    prefixed: dict[tuple[int, int, str], bool] = field(default_factory=dict)  # see ``ts_recover.prefixed``
    # The names that its code assigns after their declaration, in any function, and where. A variable whose declared type is not one
    # class (``let x: A | B = new A()``) has the type of its first value only while nothing else is assigned to it.
    assigned: dict[str, list[int]] = field(default_factory=dict)
    # Variable -> the members that its code writes on it: where, which one (None: it may be any), and the call that does, which may be of
    # an ``Object`` of the file's own.
    written: dict[str, list[tuple[int, str | None, Any]]] = field(default_factory=dict)
    checks: list[Any] = field(default_factory=list)  # each ``x instanceof Box``
    bound: dict[str, tuple | None] = field(default_factory=dict)  # what ``bind_module_name`` answered


class TsCallTracer:
    """Resolves the call sites of TS/JS files of one frontend root (graph paths under ``frontend/``)."""

    def __init__(self, graph: KnowledgeGraph, frontend_root: Path) -> None:
        from pipeline import ts_import_resolver as tsr
        from pipeline.ts_parser import replaces_require

        self.graph = graph
        self.root = frontend_root
        self._replaces_require = replaces_require
        # The import resolver ran moments ago on the same root and left what it read of the configuration here.
        self.resolver = tsr.LOADED.pop(Path(frontend_root).resolve(), None) or tsr.module_resolver(graph, frontend_root)
        self.modules: dict[str, Module | None] = {}
        self._targets: dict[tuple[str, str, str | None], Module | None] = {}
        self._exported: dict[tuple[str, str], tuple | None] = {}
        self._field_cache: dict[tuple[int, str], Any] = {}
        self._var_cache: dict[tuple[str, str], Any] = {}
        self._given: dict[str, Any] = {}  # path of a component -> the type of what it is given
        self.namesakes: dict[str, list[str]] = {}  # method -> all of its name in the same class, where it is not the only one
        self._set_on_this: dict[int, dict[str, list[Any]]] = {}
        self._checks: dict[str, dict[tuple[str, ...], list[Check]]] = {}
        self._marks: dict[str, Marks] = {}
        self._flows: dict[tuple[str, int, str], Flow] = {}
        self._bound: dict[tuple, dict[str, int | None]] = {}
        self._class_nodes: dict[str, dict[str, Any]] = {}  # path -> node id -> the class, or its declaration inside a function
        self._function_types: dict[tuple, list[tuple[Module, Any]]] = {}
        self._shapes: dict[tuple[str, int], ClassInfo] = {}
        self._busy: set = set()
        self.constants = {n.id for n in graph.iter_nodes() if n.kind == NodeKind.CONSTANT}
        self.nodes_by_file: dict[str, list] = defaultdict(list)
        for n in graph.iter_nodes():
            if n.file_path.startswith("frontend/"):
                self.nodes_by_file[n.file_path].append(n)
        # (file, name) -> each use in its value, how sure and where: of a symbol, or of a name that is none
        self.built: dict[tuple[str, str], list[_Use]] = defaultdict(list)
        self.behind: dict[tuple[str, str], dict[str, float]] = {}  # a name that is no symbol -> the symbols it is made with
        # (user, (file, name) of a module-level name) -> where the user reads it. Most lead to no link, so the places wait until one does
        self.reads: dict[tuple[str, tuple[str, str]], list[_Read]] = defaultdict(list)
        self.walked: set[str] = set()
        self.called: dict[tuple[str, str], list[Place]] = defaultdict(list)  # (caller, what it calls, renders or uses as a hook) -> where
        self.used: list[tuple[_Place, str, str]] = []  # (where, user, symbol): a constant whose name a call uses, a function that is named
        for e in graph.iter_edges():
            if e.type in (EdgeType.CALLS, EdgeType.RENDERS, EdgeType.USES_HOOK) and e.source_id.startswith("frontend/"):
                self.called[e.source_id, e.target_id] += places_of(e.metadata)
        self.guessed_ways = self._guessed_ways()
        self.stats: Counter = Counter()
        self.requests = Requests(self)
        self.loads = Loads(self)
        self.given = Given(self)
        self._asked: dict[str, dict[tuple[str, str], bool | list[str]]] = {}  # file -> what ASKED_OF_SETTINGS says of it

    # -- modules ---------------------------------------------------------------------------------------------------

    def module(self, path: str) -> Module | None:
        if path in self.modules:
            return self.modules[path]
        self.modules[path] = None
        from pipeline.ts_parser import PARSED, parse_file

        # Parsed earlier in this build: the very tree the graph's definitions came from. Re-reading the file to
        # compare cost one open per file (0.1 s on 510 files) and could only disagree if it changed mid-build.
        parsed = PARSED.pop(path, None)
        if parsed is None:
            try:
                source = read_source(self.root / path.removeprefix("frontend/"))
            except OSError:
                return None
            parsed = parse_file(path, source)
        m = Module(path=path, tree=parsed.tree, source=parsed.source, typed=parsed.typed, code=parsed.code)
        self._index(m)
        self.modules[path] = m
        return m

    def _index(self, m: Module) -> None:
        ranked: dict[str, tuple[int, str]] = {}
        methods: dict[str, dict[str, str]] = defaultdict(dict)
        numbered: list[tuple[int, str, str, str]] = []
        for n in self.nodes_by_file.get(m.path, ()):
            if n.kind == NodeKind.METHOD:
                qual = n.id[len(m.path) + 1 :].rsplit(":", 1)[0]
                cls, _, meth = qual.rpartition(".")
                methods[cls].setdefault(meth, n.id)
                shared, _, number = meth.rpartition("#")  # a private ``#name`` has nothing before its mark
                if shared and number.isdigit():
                    numbered.append((int(number), cls, shared, n.id))
            elif (n.metadata or {}).get("member"):
                at = (n.start_line, n.name)
                m.members[at] = None if at in m.members else n.id  # two on one line: which is which is not known
            elif (n.metadata or {}).get("handed") is not None:
                m.handed[n.start_line, n.metadata["handed"]] = n.id
            elif (n.metadata or {}).get("nested_in"):
                m.nested[n.start_line, n.name] = n.id
            elif (n.metadata or {}).get("whole_file"):
                m.component = n.id
            elif n.kind in _DECL_RANK:
                r = _DECL_RANK[n.kind]
                if n.name not in ranked or r < ranked[n.name][0]:
                    ranked[n.name] = (r, n.id)
        for _number, cls, shared, member in sorted(numbered):  # a stored graph can have ``size#2`` before ``size``
            first = methods[cls][shared]
            self.namesakes[member] = self.namesakes.setdefault(first, [first])
            self.namesakes[member].append(member)
        m.decls = {k: v for k, (_r, v) in ranked.items()}
        m.methods = methods
        m.own_require = self._replaces_require(m.tree.root_node)
        marks = marked(m.tree)
        if m.typed:  # in JavaScript ``a < b > (c)`` compares
            m.prefixed = prefixed(marks.get("call", []))
        for target in marks.get("assigned", []):
            _pattern_names(_unwrap(target), names := set[str]())
            for name in names:
                m.assigned.setdefault(name, []).append(target.start_byte)
            if target.parent is not None and target.parent.type == "assignment_expression" and (found := _member_written(target)):
                m.written.setdefault(found[0], []).append((target.start_byte, found[1], None))
        m.checks = marks.get("check", [])
        for call in marks.get("writer", []):
            target = _unwrap(next(iter(_arguments(call)), None))
            if target is not None and target.type in ("identifier", "this"):
                m.written.setdefault(_text(target), []).append((call.start_byte, None, call))

        for child in m.tree.root_node.children:
            if child.type == "ERROR":
                continue
            if child.type == "import_statement":
                self._index_import(m, child)
            elif child.type == "export_statement":
                self._index_export(m, child, methods)
            else:
                self._index_declaration(m, child, methods)
        for name in _var_names(m.tree.root_node):  # a ``var`` in a block is a name of the whole file
            m.variables.setdefault(name, (None, None))
        if m.component:  # the file itself is what an import of it gives
            m.decls["default"], m.exports["default"], m.has_esm = m.component, ("local", "default"), True

    def _index_import(self, m: Module, stmt: Any) -> None:
        src = stmt.child_by_field_name("source")
        if src is None:
            return
        spec = _text(src).strip("'\"`")
        for clause in stmt.named_children:
            if clause.type != "import_clause":
                continue
            for c in clause.named_children:
                if c.type == "identifier":
                    m.imports[_text(c)] = (spec, "default")
                elif c.type == "namespace_import":
                    for i in c.named_children:
                        if i.type == "identifier":
                            m.imports[_text(i)] = (spec, "*")
                elif c.type == "named_imports":
                    for s in c.named_children:
                        if s.type == "import_specifier":
                            name, alias = s.child_by_field_name("name"), s.child_by_field_name("alias")
                            if name is not None:
                                m.imports[_text(alias or name)] = (spec, _text(name))

    def _index_export(self, m: Module, stmt: Any, methods: dict) -> None:
        m.has_esm = True
        src = stmt.child_by_field_name("source")
        default = any(c.type == "default" for c in stmt.children)
        if src is not None:
            spec = _text(src).strip("'\"`")
            clause = next((c for c in stmt.named_children if c.type in ("export_clause", "namespace_export")), None)
            if clause is None:
                m.stars.append(spec)
            elif clause.type == "namespace_export":
                ident = next((c for c in clause.named_children if c.type in ("identifier", "string")), None)
                if ident is not None:
                    m.exports[_text(ident).strip("'\"")] = ("ns", spec)
            else:
                for s in clause.named_children:
                    if s.type == "export_specifier":
                        name, alias = s.child_by_field_name("name"), s.child_by_field_name("alias")
                        m.exports[_text(alias or name)] = ("from", spec, _text(name))
            return
        decl = stmt.child_by_field_name("declaration")
        if decl is not None:
            for name in self._index_declaration(m, decl, methods):
                m.exports[name] = ("local", name)
                if default:
                    m.exports["default"] = ("local", name)
            return
        clause = next((c for c in stmt.named_children if c.type == "export_clause"), None)
        if clause is not None:
            for s in clause.named_children:
                if s.type == "export_specifier":
                    name, alias = s.child_by_field_name("name"), s.child_by_field_name("alias")
                    m.exports[_text(alias or name)] = ("local", _text(name))
            return
        if default:
            value = stmt.child_by_field_name("value")
            if value is None:
                value = next((c for c in stmt.named_children if c.type not in ("comment", "decorator")), None)
            value = _unwrap(value)
            is_made = value is not None and value.type == "call_expression"
            if value is not None and is_made:  # export default memo(Comp)
                args = value.child_by_field_name("arguments")
                first = next((a for a in args.named_children), None) if args is not None else None
                value = _unwrap(first)
            if value is not None and value.type == "identifier":
                m.exports["default"] = ("local", _text(value))
            elif value is not None and value.type == "object" and not is_made:  # as after ``const lib = { ... }``
                m.variables["default"] = (None, value)
                m.exports["default"] = ("local", "default")

    def _index_declaration(self, m: Module, decl: Any, methods: dict) -> list[str]:
        """Record a top-level declaration; returns the names it binds."""
        t = decl.type
        if t == "function_signature":
            m.functions.setdefault(_text(decl.child_by_field_name("name")), []).append(decl)
            return []
        if t in ("function_declaration", "generator_function_declaration"):
            name = _text(decl.child_by_field_name("name"))
            m.functions.setdefault(name, []).append(decl)
            ret = decl.child_by_field_name("return_type")
            if ret is not None:
                m.returns[name] = ret
            return [name]
        if t in _CLASSES:
            info = self.class_info(m, decl, methods)
            if info is None:
                return []
            m.classes[info.name] = info
            return [info.name]
        if t in ("lexical_declaration", "variable_declaration"):
            names = []
            for d in decl.named_children:
                if d.type != "variable_declarator":
                    continue
                name, value = d.child_by_field_name("name"), d.child_by_field_name("value")
                if name is None:
                    continue
                if name.type == "identifier":
                    n = _text(name)
                    names.append(n)
                    m.variables[n] = (d.child_by_field_name("type"), value)
                    fn = _unwrap(value)
                    if fn is not None and fn.type in _FUNCTIONS:
                        m.functions.setdefault(n, []).append(fn)
                    if fn is not None and fn.type in _FUNCTIONS and fn.child_by_field_name("return_type") is not None:
                        m.returns[n] = fn.child_by_field_name("return_type")
                    if _is_require(value) and not m.own_require:
                        m.imports[n] = (_require_spec(value), "*")
                        m.required.add(n)
                elif not _is_require(value) or m.own_require:
                    parts: set[str] = set()
                    _pattern_names(name, parts)
                    names += sorted(parts)
                    m.variables.update(dict.fromkeys(parts, (None, None)))
                    m.taken.update(dict.fromkeys(parts, (name, value)))
                elif name.type == "object_pattern":
                    spec = _require_spec(value)
                    for p in name.named_children:
                        if p.type == "shorthand_property_identifier_pattern":
                            m.imports[_text(p)] = (spec, _text(p))
                            m.required.add(_text(p))
                        elif p.type == "pair_pattern":
                            key, val = p.child_by_field_name("key"), p.child_by_field_name("value")
                            if key is not None and val is not None and val.type == "identifier":
                                m.imports[_text(val)] = (spec, _text(key))
                                m.required.add(_text(val))
            return names
        if t in ("interface_declaration", "type_alias_declaration"):
            m.types[_text(decl.child_by_field_name("name"))] = decl.child_by_field_name("body") or decl.child_by_field_name("value")
            info = self.shape_info(m, decl)
            if info is not None:
                m.classes.setdefault(info.name, info)
            return [_text(decl.child_by_field_name("name"))]
        if t == "enum_declaration":
            return [_text(decl.child_by_field_name("name"))]
        return []

    def shape_info(self, m: Module, decl: Any) -> ClassInfo | None:
        """An interface or object type alias: its property types, and in ``typed`` the members that may be functions."""
        name = _text(decl.child_by_field_name("name"))
        body = decl.child_by_field_name("body") if decl.type == "interface_declaration" else decl.child_by_field_name("value")
        if not name or body is None or body.type not in ("object_type", "interface_body", "intersection_type"):
            return None
        info = ClassInfo(module=m, name=name, node_id=None, shape=True, methods=dict(m.methods.get(name, {})))
        self._read_shape(info, body)
        for h in decl.named_children:
            if h.type == "extends_type_clause":
                bases = [b for b in h.named_children if b.type != "comment"]
                info.heritage, info.parts = (bases[0], []) if len(bases) == 1 else (None, bases)
        return info

    def shape_in_place(self, m: Module, body: Any) -> ClassInfo:
        """An object type written where it is used (``{ store }: { store: Store }``)."""
        key = (m.path, body.start_byte)
        if key not in self._shapes:
            self._shapes[key] = ClassInfo(module=m, name="", node_id=None, shape=True)
            self._read_shape(self._shapes[key], body)
        return self._shapes[key]

    @staticmethod
    def _read_shape(info: ClassInfo, body: Any) -> None:
        if body.type == "intersection_type":
            parts = _joined_types(body)
            written = [p for p in parts if p.type == "object_type"]
            info.joined, info.parts = True, [p for p in parts if p not in written[:1]]
            body = written[0] if written else None
        for p in body.named_children if body is not None else ():
            if p.type == "property_signature":
                pname, ann = p.child_by_field_name("name"), p.child_by_field_name("type")
                if pname is not None and ann is not None:
                    info.fields[_text(pname)] = ("ann", ann)
                    info.typed.setdefault(_text(pname), p)
            elif p.type == "method_signature":
                name_node = p.child_by_field_name("name")
                info.fields.setdefault(_text(name_node), ("method", None))
                info.typed.setdefault(_text(name_node), p)
                info.functions.setdefault(_text(name_node), []).append(p)

    def class_info(self, m: Module, decl: Any, methods: dict | None = None) -> ClassInfo | None:
        name_node = decl.child_by_field_name("name")
        if name_node is None:
            return None
        name = _text(name_node)
        if methods is None:
            methods = {}
        info = ClassInfo(
            module=m,
            name=name,
            node_id=m.decls.get(name)
            if decl.parent == m.tree.root_node or (decl.parent is not None and decl.parent.type == "export_statement")
            else None,
            methods=dict(methods.get(name, {})),
        )
        for h in decl.named_children:
            if h.type == "class_heritage":
                for clause in h.named_children:
                    if clause.type == "extends_clause":
                        info.heritage = clause.child_by_field_name("value") or next(iter(clause.named_children), None)
        info.body = body = decl.child_by_field_name("body")
        for member in body.named_children if body is not None else ():
            if member.type in ("public_field_definition", "property_definition", "field_definition"):
                fname = member.child_by_field_name("name") or member.child_by_field_name("property")
                if fname is None:
                    continue
                ann, value = member.child_by_field_name("type"), member.child_by_field_name("value")
                if ann is not None:
                    info.fields[_text(fname)] = ("ann", ann)
                    info.typed[_text(fname)] = member
                elif value is not None:
                    info.fields[_text(fname)] = ("expr", value)
                    fn = _unwrap(value)
                    if fn.type in _FUNCTIONS:
                        info.functions.setdefault(_text(fname), []).append(fn)
                    if fn.type in _FUNCTIONS and (ret := fn.child_by_field_name("return_type")) is not None:
                        info.returns.setdefault(_text(fname), ret)
            elif member.type in ("method_definition", "abstract_method_signature", "method_signature"):
                mname = _text(member.child_by_field_name("name"))
                accessor = next((c.type for c in member.children if c.type in ("get", "set")), None)
                if accessor is None:
                    info.functions.setdefault(mname, []).append(member)
                if member.type == "abstract_method_signature" and accessor != "set":
                    info.typed.setdefault(mname, member)
                ret = member.child_by_field_name("return_type")
                if accessor == "get" and ret is not None:
                    info.fields.setdefault(mname, ("ann", ret))
                elif ret is not None:
                    info.returns.setdefault(mname, ret)
                if mname == "constructor":
                    self._constructor_fields(info, member)
        return info

    @staticmethod
    def _constructor_fields(info: ClassInfo, ctor: Any) -> None:
        params = ctor.child_by_field_name("parameters")
        for p in params.named_children if params is not None else ():
            if p.type in ("required_parameter", "optional_parameter") and any(
                c.type in ("accessibility_modifier", "readonly", "override_modifier") for c in p.children
            ):
                pat, ann = p.child_by_field_name("pattern"), p.child_by_field_name("type")
                if pat is not None and pat.type == "identifier" and ann is not None:
                    info.fields.setdefault(_text(pat), ("ann", ann))
        stack = [ctor.child_by_field_name("body")]
        while stack:
            n = stack.pop()
            if n is None:
                continue
            for c in n.named_children:
                if c.type == "assignment_expression":
                    left, right = c.child_by_field_name("left"), c.child_by_field_name("right")
                    if left is not None and left.type == "member_expression" and _text(left.child_by_field_name("object")) == "this":
                        info.fields.setdefault(_text(left.child_by_field_name("property")), ("expr", right))
                if c.type not in _FUNCTIONS and c.type not in _CLASSES:
                    stack.append(c)

    # -- binding and exports ---------------------------------------------------------------------------------------

    def target(self, m: Module, spec: str, loaded_by: str | None = None) -> Module | None:
        key = (m.path, spec, loaded_by)
        if key in self._targets:
            return self._targets[key]
        self._targets[key] = None
        found = self.resolver.resolve(spec, m.path.removeprefix("frontend/"), loaded_by)
        result = self.module(f"frontend/{found.path}") if found is not None else None
        self._targets[key] = result
        return result

    def _guessed_ways(self) -> dict[str, set[str]]:
        """Package -> the files from which a guessed import leads into it, their own or one of a file they reach. Taken from
        the stored imports, so that it does not depend on which files this run reads."""
        files = {n.id: n.file_path for nodes in self.nodes_by_file.values() for n in nodes if n.kind == NodeKind.FILE}
        imports = [e for e in self.graph.get_edges(EdgeType.IMPORTS) if e.source_id in files and e.target_id in files]
        ways: dict[str, set[str]] = defaultdict(set)
        guessed = [e for e in imports if (e.metadata or {}).get("guess")]
        importers: dict[str, set[str]] = defaultdict(set)
        for e in imports if guessed else ():
            importers[files[e.target_id]].add(files[e.source_id])
        for e in guessed:
            home, todo = self.resolver.package_around(files[e.target_id].removeprefix("frontend/")), [files[e.source_id]]
            while todo:
                path = todo.pop()
                if path not in ways[home]:
                    ways[home].add(path)
                    todo += importers[path]
        return ways

    def is_guess(self, user: str, target: str) -> bool:
        """Whether a link into another package may go through an entry of which the source is only a guess."""
        if not self.guessed_ways:
            return False
        source, node = self.graph.get_node(user), self.graph.get_node(target)
        if source is None or node is None:
            return False
        ends = source.file_path.removeprefix("frontend/"), node.file_path.removeprefix("frontend/")
        return any(
            source.file_path in files and below(ends[1], home) and not below(ends[0], home) for home, files in self.guessed_ways.items()
        )

    def resolve_export(self, m: Module, name: str) -> tuple | None:
        """What ``name`` exported by module ``m`` is: ("local", module, local name), ("ns", module), or ("package", specifier,
        name) for what a package outside the repository exports; None also where two ``export *`` give different ones. Each
        module is asked once for a name, however many routes lead to it, as in ECMAScript's ResolveExport: barrels that
        export each other double the routes at every step."""
        key = (m.path, name)
        if key not in self._exported:
            found: dict[tuple, tuple] = {}
            unseen: set[tuple | None] = set()  # what an ``export *`` that leads out of the repository may give
            asked: set[tuple[str, str]] = set()
            todo = [(m, name)]
            while todo:
                at, wanted = todo.pop()
                if (at.path, wanted) in asked:
                    continue
                asked.add((at.path, wanted))
                step = self._exported_by(at, wanted)
                if step is None and wanted != "default" and wanted not in at.exports:
                    for spec in at.stars:
                        if (t := self.target(at, spec)) is not None:
                            todo.append((t, wanted))
                        else:
                            unseen.add(self.of_package(at, spec, wanted))
                elif step is not None and step[0] == "from":
                    todo.append(step[1:])
                elif step is not None:
                    found[_ident(step)] = step
            answers = list(found.values()) or list(unseen)  # a name that no module here has comes from the one that is not here
            self._exported[key] = answers[0] if len(answers) == 1 else None
        return self._exported[key]

    def _exported_by(self, m: Module, name: str) -> tuple | None:
        """What a module says itself of a name it exports: the binding, or ("from", module, name) where to ask next."""
        e = m.exports.get(name)
        if e is None:  # CommonJS has no list of exports
            return ("local", m, name) if not m.has_esm and name != "default" and name in m.decls else None
        if e[0] == "local":
            return self._bound_by(m, e[1])
        t, name = self.target(m, e[1]), "*" if e[0] == "ns" else e[2]
        return self.of_package(m, e[1], name) if t is None else ("ns", t) if name == "*" else ("from", t, name)

    def of_package(self, m: Module, specifier: str, name: str) -> tuple | None:
        """``name`` of the package outside the repository that ``specifier`` means in ``m``: ``*`` is all it exports. None
        when the specifier means no package, as an alias to a file that another program generates."""
        return ("package", specifier, name) if self.resolver.is_package(specifier, m.path.removeprefix("frontend/")) else None

    def _bound_by(self, m: Module, name: str) -> tuple | None:
        """As ``_exported_by``, for a module-level name: its own declaration, or what it imports under that name."""
        if name in m.decls or name in m.classes or name in m.variables:
            if name not in m.imports:
                return ("local", m, name)
        imp = m.imports.get(name)
        if imp is None:
            return ("local", m, name) if name in m.decls else None
        t = self.target(m, imp[0], "require" if name in m.required else None)
        return self.of_package(m, *imp) if t is None else ("ns", t) if imp[1] == "*" else ("from", t, imp[1])

    def bind_module_name(self, m: Module, name: str) -> tuple | None:
        """A module-level name of ``m``: its own declaration, or what it imports under that name. Asked at every use of a name."""
        if name not in m.bound:
            step = self._bound_by(m, name)
            m.bound[name] = self.resolve_export(step[1], step[2]) if step is not None and step[0] == "from" else step
        return m.bound[name]

    # -- types -----------------------------------------------------------------------------------------------------

    def class_named(self, m: Module, ref: Any) -> ClassInfo | None:
        """The class a type or value reference names in module ``m`` (identifier, ``ns.C``)."""
        b = self.bind_reference(m, ref)
        held = self.held_by(b) if b is not None else None
        return held[1].classes.get(held[2]) if held is not None else None

    def bind_reference(self, m: Module, ref: Any) -> tuple | None:
        """The module-level declaration a type or value reference (identifier, ``ns.C``) names in module ``m``."""
        if ref is None:
            return None
        if ref.type in ("identifier", "type_identifier"):
            b = self.bind_module_name(m, _text(ref))
        elif ref.type in ("member_expression", "nested_type_identifier"):
            parts = _text(ref).split(".")
            b = self.bind_module_name(m, parts[0])
            for p in parts[1:]:
                b = self.resolve_export(b[1], p) if b is not None and b[0] == "ns" else None
        else:
            return None
        return b if b is not None and b[0] == "local" else None

    def whole_module(self, m: Module, ref: Any, seen: frozenset[str] = frozenset()) -> tuple | None:
        """The declaration that a name stands for when it is all that a CommonJS module gives: ``module.exports = Model``, also where a
        module passes on another's, ``module.exports = require('./model')``."""
        if _is_require(ref):
            spec, required = _require_spec(ref), True
        elif _text(ref) in m.imports and _text(ref) not in m.assigned and m.imports[_text(ref)][1] in ("*", "default"):
            spec, required = m.imports[_text(ref)][0], _text(ref) in m.required
        else:
            return None
        at = self.target(m, spec, "require" if required else None)
        if at is None or at.has_esm or at.path in seen:
            return None
        given = None
        for child in at.tree.root_node.named_children:
            expr = child.named_child(0) if child.type == "expression_statement" else None
            is_whole = False
            while expr is not None and expr.type == "assignment_expression":  # exports = module.exports = Model
                is_whole |= _text(expr.child_by_field_name("left")) == "module.exports"
                expr = expr.child_by_field_name("right")
            given = expr if is_whole else given
        return (self.bind_reference(at, given) or self.whole_module(at, given, seen | {at.path})) if given is not None else None

    def outside_name(self, m: Module, ref: Any, is_local: bool) -> dict[str, str]:
        """What a type or value that is none of the project's is called: its ``name``, with the ``package`` that exports it under this name,
        however the file calls it; the name alone for one of the language's own; ``unknown`` for what cannot be followed, ``mixin(Base)``."""
        written = " ".join(_text(ref).split())
        if ref.type not in _NAMES or is_local:
            return {"unknown": written}
        first, *more = written.split(".")
        bound = self.bind_module_name(m, first)
        if bound is not None and bound[0] == "package":
            whole = bound[2] in ("default", "*")
            return {"name": ".".join([*([] if whole else [bound[2]]), *more]), "package": bound[1]}
        return {"unknown": written} if first in m.imports or first in m.variables or first in m.decls else {"name": written}

    @staticmethod
    def is_builtin(m: Module, ref: Any) -> bool:
        """Whether a name can only mean what the language provides: nothing in the file declares or imports it."""
        name = _text(ref)
        if name.startswith("globalThis."):
            return True
        return (
            ref.type in ("identifier", "type_identifier")
            and not any(name in names for names in (m.imports, m.decls, m.classes, m.variables, m.types))
            and _type_parameter(ref) is None
            and not TsCallTracer.is_shadowed(ref)
        )

    def of_library(self, m: Module, fn: Any) -> str | None:
        """``Object.assign`` for a called function that is the language's own, also through ``globalThis``; None for any other, as when
        the file has an ``Object`` of its own."""
        if fn is None or fn.type != "member_expression":
            return None
        holder, name = fn.child_by_field_name("object"), _text(fn.child_by_field_name("property"))
        if holder.type == "member_expression" and _text(holder.child_by_field_name("object")) == "globalThis":
            holder, first = holder.child_by_field_name("object"), _text(holder.child_by_field_name("property"))
        else:
            first = _text(holder)
        ours = holder.type != "identifier" or not self.is_builtin(m, holder) or self.scope_of(m, holder) is not None
        return None if ours else f"{first}.{name}"

    def promised(self, m: Module, ann: Any) -> Any:
        """``T`` of ``Promise<T>``, else the type itself."""
        n = next(iter(ann.named_children), ann) if ann.type == "type_annotation" else ann
        if n.type == "generic_type" and self.is_builtin(m, name := n.child_by_field_name("name")) and _text(name) in builtin.PROMISES:
            return n.child_by_field_name("type_arguments").named_children[0]
        return ann

    def signatures_of(self, m: Module, ann: Any, depth: int = 0) -> tuple[Module, list[Any]] | None:
        """The return annotations of a function type, and the module they are written in; None for any other type.
        Follows aliases, interfaces with call signatures, ``typeof f`` and unions (``(() => void) | undefined``)."""
        if ann is None or depth > 8:
            return None
        t = ann.type
        if t in ("type_annotation", "parenthesized_type", "readonly_type"):
            return self.signatures_of(m, next(iter(ann.named_children), None), depth + 1)
        if t == "function_type" or t in _METHOD_SIGNATURES:
            return m, [ann.child_by_field_name("return_type")]
        if t == "union_type":
            found = [s for c in ann.named_children if (s := self.signatures_of(m, c, depth + 1)) is not None]
            return found[0] if len(found) == 1 else (m, []) if found else None
        if t in ("object_type", "interface_body"):
            calls = [c.child_by_field_name("return_type") for c in ann.named_children if c.type == "call_signature"]
            return (m, calls) if calls else None
        if t == "type_query":
            ref = next(iter(ann.named_children), None)
            b = self.bind_reference(
                m, ref.child_by_field_name("function") if ref is not None and ref.type == "instantiation_expression" else ref
            )
            return (b[1], [b[1].returns.get(b[2])]) if b is not None and self._decl_node(b[1], b[2]) is not None else None
        if t in ("type_identifier", "nested_type_identifier", "generic_type"):
            ref = ann.child_by_field_name("name") if t == "generic_type" else ann
            b = self.bind_reference(m, ref)
            if b is None:
                return (m, []) if self.is_builtin(m, ref) and _text(ref) == "Function" else None
            return self.signatures_of(b[1], b[1].types.get(b[2]), depth + 1)
        return None

    def ty_from_annotation(self, m: Module, ann: Any, depth: int = 0) -> Any:
        n = ann
        if n is None or depth > 8:
            return None
        if n.type == "type_annotation":
            n = next(iter(n.named_children), None)
            if n is None:
                return None
        t = n.type
        if t in ("type_identifier", "nested_type_identifier"):
            c = self.class_named(m, n) if _type_parameter(n) is None and not self.is_shadowed(n) else None
            return ("class", c) if c is not None else None
        if t == "generic_type":
            base = n.child_by_field_name("name")
            args_node = n.child_by_field_name("type_arguments")
            args = list(args_node.named_children) if args_node is not None else []
            bname = _text(base).removeprefix("globalThis.") if self.is_builtin(m, base) else ""
            if bname in builtin.ITERABLES and args:
                inner = self.ty_from_annotation(m, args[0], depth + 1)
                return ("elem", inner) if inner else None
            if (bname in builtin.MAPS or bname == "Record") and args:
                inner = self.ty_from_annotation(m, args[-1], depth + 1)
                return ("map", inner) if inner else None
            if bname in builtin.PROMISES and args:
                inner = self.ty_from_annotation(m, args[0], depth + 1)
                return ("promise", inner) if inner else None
            c = self.class_named(m, base) if not self.is_shadowed(base) else None
            return ("class", c) if c is not None else None
        if t == "array_type":
            inner = self.ty_from_annotation(m, next(iter(n.named_children), None), depth + 1)
            return ("elem", inner) if inner else None
        if t in ("readonly_type", "parenthesized_type"):
            return self.ty_from_annotation(m, next(iter(n.named_children), None), depth + 1)
        if t in ("object_type", "intersection_type"):
            return ("class", self.shape_in_place(m, n))
        if t == "union_type":
            members = []
            stack = [n]
            while stack:
                u = stack.pop()
                for c in u.named_children:
                    if c.type == "union_type":
                        stack.append(c)
                    elif not (c.type in ("literal_type", "predefined_type") and _text(c) in ("null", "undefined", "void")):
                        members.append(c)
            return self.ty_from_annotation(m, members[0], depth + 1) if len(members) == 1 else None
        return None

    def functions_of(self, types: list[tuple[Module, Any]], depth: int = 0) -> list[tuple[Module, Any]]:
        """Every function type the given types can be: through aliases, unions, intersections, interfaces with call
        signatures and the constraint of a signature's own type parameter. ``(module, None)`` stands for a type that may
        be a function and cannot be read here, so whoever asks for agreement gets none."""
        found: list[tuple[Module, Any]] = []
        for m, ann in types:
            if ann is None or depth > _MAX_CHAIN:
                found.append((m, None))
                continue
            key = (m.path, ann.start_byte, ann.end_byte, ann.type)
            if key not in self._function_types:
                self._function_types[key] = []  # a type that refers to itself adds nothing to itself
                self._function_types[key] = self._functions_of(m, ann, depth)
            found += self._function_types[key]
        return found

    def _functions_of(self, m: Module, ann: Any, depth: int) -> list[tuple[Module, Any]]:
        t = ann.type
        if t in ("function_type", "function_signature") or t in _METHOD_SIGNATURES:
            return [(m, ann)]
        if t in ("type_annotation", "parenthesized_type", "readonly_type", "union_type", "intersection_type", "constraint"):
            return self.functions_of([(m, c) for c in ann.named_children if c.type != "comment"], depth + 1)
        if t in ("object_type", "interface_body"):
            return [(m, c) for c in ann.named_children if c.type == "call_signature"]
        if t in ("property_signature", "public_field_definition"):
            return self.functions_of([(m, ann.child_by_field_name("type"))], depth + 1)
        if t in ("literal_type", "template_literal_type", "array_type", "tuple_type"):
            return []
        if t == "predefined_type":
            return [(m, None)] if _text(ann) in ("any", "unknown", "object") else []
        if t in ("type_identifier", "nested_type_identifier", "generic_type"):
            ref = ann.child_by_field_name("name") if t == "generic_type" else ann
            parameter = _type_parameter(ref)
            if parameter is not None:
                return self.functions_of([(m, _inferred_constraint(parameter))], depth + 1)
            b = self.bind_reference(m, ref) if not self.is_shadowed(ref) else None
            if b is not None and b[2] in b[1].types:
                return self.functions_of([(b[1], b[1].types[b[2]])], depth + 1)
            if b is not None and b[2] in b[1].classes:
                return []
        return [(m, None)]

    def takes_void(self, m: Module, ann: Any, depth: int = 0) -> bool | None:
        """Whether ``void`` is one of the types an annotation names; None when that cannot be read."""
        if ann is None or depth > _MAX_CHAIN:
            return None if ann is not None else False
        t = ann.type
        if t in ("type_annotation", "parenthesized_type", "union_type", "constraint"):
            parts = [self.takes_void(m, c, depth + 1) for c in ann.named_children if c.type != "comment"]
            return True if True in parts else None if None in parts else False
        if t == "predefined_type":
            return _text(ann) == "void"
        if t == "type_identifier" and _type_parameter(ann) is None and not self.is_shadowed(ann):
            b = self.bind_reference(m, ann)
            if b is None:
                return False if self.is_builtin(m, ann) else None
            return self.takes_void(b[1], b[1].types[b[2]], depth + 1) if b[2] in b[1].types else False
        known = ("literal_type", "array_type", "tuple_type", "function_type", "object_type", "interface_body", "template_literal_type")
        return False if t in known else None

    def takes(self, m: Module, ann: Any, arg: Any, depth: int = 0) -> bool | None:
        """Whether a declared type takes an argument that is a function or a literal; None when that cannot be read."""
        kind = "function" if arg.type in _FUNCTIONS else _LITERAL_TYPES.get(arg.type)
        if ann is None or kind is None or depth > _MAX_CHAIN:
            return None
        t = ann.type
        if t in ("type_annotation", "parenthesized_type", "union_type", "intersection_type", "constraint"):
            parts = [self.takes(m, c, arg, depth + 1) for c in ann.named_children if c.type != "comment"]
            first, last = (False, True) if t == "intersection_type" else (True, False)
            return first if first in parts else None if None in parts else last
        if t == "predefined_type":
            return _text(ann) in ("any", "unknown", kind) or (kind == "function" and _text(ann) == "object")
        if t == "literal_type":  # which value it is, only the compiler tells: 10 is 0xa, and "b" is "\\x62"
            return None if _LITERAL_TYPES.get(ann.named_children[0].type, kind) == kind != "function" else False
        if t in ("array_type", "tuple_type"):
            return False
        if t in ("function_type", "template_literal_type"):
            return kind == "function" if t == "function_type" else None if kind == "string" else False
        if t in ("type_identifier", "nested_type_identifier", "generic_type"):
            ref = ann.child_by_field_name("name") if t == "generic_type" else ann
            parameter = _type_parameter(ref)
            if parameter is not None:
                constraint = _inferred_constraint(parameter)
                return self.takes(m, constraint, arg, depth + 1) if constraint is not None else None
            b = self.bind_reference(m, ref) if not self.is_shadowed(ref) else None
            if b is not None and b[2] in b[1].types:
                return self.takes(b[1], b[1].types[b[2]], arg, depth + 1)
        if t in ("object_type", "interface_body") and any(c.type == "call_signature" for c in ann.named_children):
            return kind == "function"
        return None

    @staticmethod
    def is_shadowed(ref: Any) -> bool:
        """Whether a type name means a class or type declared in a block around it, not one of the module."""
        name, node = _text(ref).partition(".")[0], ref.parent
        while node is not None:
            if node.type in ("statement_block", "switch_body"):
                clauses = [node] if node.type == "statement_block" else node.named_children
                declared = (c for clause in clauses for c in clause.named_children if c.type in _TYPE_DECLARATIONS)
                if any(_text(c.child_by_field_name("name")) == name for c in declared):
                    return True
            node = node.parent
        return False

    def functions_named(self, b: tuple | None, depth: int = 0) -> list[tuple[Module, Any]]:
        """The declarations of a module-level function, or of what a variable holds."""
        if b is None or b[0] != "local" or depth > 8:
            return []
        _, m, name = b
        if name in m.functions:
            return _overloads(m, m.functions[name])
        ann, value = m.variables.get(name, (None, None))
        if ann is not None:
            return self.functions_of([(m, ann)])
        value = _unwrap(value)
        if value is not None and value.type == "identifier":
            return self.functions_named(self.bind_module_name(m, _text(value)), depth + 1)
        return []

    def held_by(self, b: tuple) -> tuple:
        """The function or class a second name stands for (``const add = insert``), through any number of names, or the
        binding itself. A declared type or a later assignment makes the name its own."""
        seen, at = set(), b
        while at is not None and at[0] == "local" and (at[1].path, at[2]) not in seen:
            _, m, name = at
            if name in m.functions or name in m.classes:
                return at
            seen.add((m.path, name))
            ann, value = m.variables.get(name, (None, None))
            if ann is not None or value is None or name in m.assigned:
                break
            at = self.bind_reference(m, value)
        return b

    def base_of(self, c: ClassInfo) -> ClassInfo | None:
        return self.class_named(c.module, c.heritage) if c.heritage is not None else None

    def _chain(self, c: ClassInfo, name: str) -> Iterator[ClassInfo]:
        """The types in which a member of *c* called *name* is looked for, in order: its own and its bases'. None of the
        parts of ``A & B`` when several have it, or one is not known."""
        at, seen = c, frozenset[int]()
        while at is not None and id(at) not in seen and len(seen) < _MAX_CHAIN:
            if at.joined or at.parts:
                ways = self._ways(at, name, seen)
                yield from ways[0] if ways and len(ways) == 1 else ()
                return
            seen |= {id(at)}
            yield at
            at = self.base_of(at)

    def _ways(self, c: ClassInfo, name: str, seen: frozenset[int] = frozenset()) -> list[list[ClassInfo]] | None:
        """The types from *c* to each one that declares the member: several where parts of ``A & B`` do, at any depth. Empty
        when none does; None when a type that may have it is not known."""
        line: list[ClassInfo] = []
        at: ClassInfo | None = c
        while at is not None and id(at) not in seen:
            if len(seen) >= _MAX_CHAIN:
                return None
            seen |= {id(at)}
            if not at.joined:
                line.append(at)
                if at.declares(name):
                    return [line]
            if at.joined or at.parts:
                ways = self._parts_with(at, name, seen)
                return None if ways is None else [line + way for way in ways]
            if at.heritage is not None and self.base_of(at) is None:
                return None
            at = self.base_of(at)
        return []

    def _parts_with(self, c: ClassInfo, name: str, seen: frozenset[int]) -> list[list[ClassInfo]] | None:
        """``_ways`` through the parts of ``A & B``, or through the first of several bases that has the member."""
        found = [[c]] if c.joined and c.declares(name) else []
        for part in c.parts:
            ty = self.ty_from_annotation(c.module, part)
            ways = self._ways(ty[1], name, seen) if ty and ty[0] == "class" else None
            if ways is None:
                return None
            if ways and not c.joined:
                return ways
            found += [way for way in ways if all(way[-1] is not other[-1] for other in found)]
        return found

    def choices(self, c: ClassInfo, name: str) -> list[str]:
        """The methods called *name* where several parts of ``A & B`` have one: they are overloads, and only the type checker
        knows which one a call takes."""
        ways = self._ways(c, name) or []
        return [way[-1].methods[name] for way in ways if name in way[-1].methods] if len(ways) > 1 else []

    @cached_property
    def used_uncalled(self) -> set[str]:
        """The names that functions and methods have anywhere: only a member with one of them is looked up where nothing calls it."""
        kinds = (NodeKind.METHOD, NodeKind.FUNCTION)
        return {n.name for nodes in self.nodes_by_file.values() for n in nodes if n.kind in kinds}

    @cached_property
    def fields(self) -> set[str]:
        """The names that fields have anywhere."""
        return {n.name for n in self.graph.iter_nodes() if n.kind == NodeKind.FIELD}

    def of_that_name(self, method: str, *, static: bool, written: bool = False) -> str:
        """The one that is meant of a getter, a setter and a static member with the same name in a class."""
        for each in self.namesakes.get(method, ()):
            node = self.graph.get_node(each)
            meta = (node.metadata or {}) if node is not None else {}
            if bool(meta.get("is_static")) == static and (meta.get("accessor") == "set") == written:
                return each
        return method

    def method_of(self, c: ClassInfo, name: str) -> tuple[ClassInfo, str] | None:
        for k in self._chain(c, name):
            if name in k.methods:
                return k, k.methods[name]
            if name in k.fields:  # a field (re)declared here shadows the inherited method
                return None
        return None

    def returned(self, functions: list[tuple[Module, Any]], args: list[Any]) -> Any:
        """What a call with these arguments returns: the type all overloads that can take them agree on."""
        return _agreed(
            [
                self.ty_from_annotation(m, f.child_by_field_name("return_type")) if f is not None else None
                for m, f in functions
                if _accepts(self, m, f, args)
            ]
        )

    def typed_signatures(self, c: ClassInfo, name: str) -> tuple[Module, list[Any]] | None:
        """``signatures_of`` a member with a declared type, read when it is needed: an update traces changed files only,
        and they call members of the unchanged ones."""
        if name not in c.signatures:
            member = c.typed.get(name)
            declared = member if member is None or member.type in _METHOD_SIGNATURES else member.child_by_field_name("type")
            c.signatures[name] = self.signatures_of(c.module, declared)
        return c.signatures[name]

    def method_return(self, c: ClassInfo, name: str, args: list[Any]) -> Any:
        for k in self._chain(c, name):
            if name in k.functions:
                return self.returned(_overloads(k.module, k.functions[name]), args)
            if name in k.returns:
                return self.ty_from_annotation(k.module, k.returns[name])
            if (signature := self.typed_signatures(k, name)) is not None:
                m, returns = signature
                return _agreed([self.ty_from_annotation(m, ret) for ret in returns])
            if name in k.methods:
                return None
        return None

    def field_ty(self, c: ClassInfo, name: str) -> Any:
        """The type of a field: the written one, or that of each value which the class or a base of it puts there."""
        values: list[tuple[ClassInfo, Any]] = []
        for k in self._chain(c, name):
            how, node = k.fields.get(name, ("", None))
            if how in ("ann", "method"):
                return self.ty_from_annotation(k.module, node) if how == "ann" else None
            values += [(k, value) for value in ([node] if how == "expr" else []) + self.set_on_this(k).get(name, []) if (k, value) not in values]
        key = (id(c), name)
        if values and key not in self._field_cache:
            if key in self._busy:
                return None
            self._busy.add(key)
            self._field_cache[key] = self._field_ty(values)
            self._busy.discard(key)
        return self._field_cache.get(key)

    def _field_ty(self, values: list[tuple[ClassInfo, Any]]) -> Any:
        types: list[Any] = []
        first = None  # TypeScript lets only what fits the first value take its place
        for k, value in values:
            walker = _Walker(self, k.module)
            if k.body is not None:
                walker.classes_at[k.body.parent.id] = k
            ty = walker.infer_there(value) if value is not None else None
            if ty is None and value is not None and self.is_nothing(k.module, _unwrap(value)):
                ty = _NOTHING
            if ty is None and first is not None:
                if value is None or walker.is_untyped(value):
                    types.append(None)
                ty = first
            elif first is None and ty is not None and k.module.typed:
                first = ty if all(option[0] in _OF_A_TYPE for option in (ty[1] if ty[0] == "one of" else [ty])) else None
            types.append(ty)
        return _agreed(types)

    def set_on_this(self, c: ClassInfo) -> dict[str, list[Any]]:
        """Field -> each value that a method of a class puts there, ``this.store = new Store()``; None for one that is not written
        there alone, ``[this.store] = stores``."""
        if id(c) not in self._set_on_this:
            self._set_on_this[id(c)] = _set_on_this(c.body) if c.body is not None else {}
        return self._set_on_this[id(c)]

    def flow(self, m: Module, name: str, scope: Any) -> Flow | None:
        """How the values of a variable follow one another; None when it keeps its first one."""
        flow = self.variable(m, name, scope) if name in m.assigned else None
        return flow if flow is not None and flow.values > 1 else None

    def variable(self, m: Module, name: str, scope: Any) -> Flow:
        key = (m.path, scope.id, name)
        if key not in self._flows:
            self._flows[key] = Flow(self.marks(m), scope, name, lambda node: self.bound_in(m, node))
        return self._flows[key]

    def marks(self, m: Module) -> Marks:
        if m.path not in self._marks:
            self._marks[m.path] = Marks(m.tree.root_node)
        return self._marks[m.path]

    def checks(self, m: Module) -> dict[tuple[str, ...], list[Check]]:
        if m.path not in self._checks:
            self._checks[m.path] = checks_of(m.checks, self.marks(m))
        return self._checks[m.path]

    def is_one(self, c: ClassInfo, cls: ClassInfo) -> bool:
        """Whether a class is another one or built on it."""
        at: ClassInfo | None = c
        for _ in range(_MAX_CHAIN):
            if at is None or at is cls or (at.node_id is not None and at.node_id == cls.node_id):
                return at is not None
            at = self.base_of(at)
        return False

    def after_writes(self, m: Module, function: Any, name: str, ty: Any) -> Any:
        """The type of a variable that holds an object, when a function or file also writes to it: a member that
        ``book.stamp = other`` replaces may be the first one or another."""
        if not _has_object(ty):
            return ty
        written = {
            member
            for at, member, call in m.written.get(name, ())
            if function.start_byte <= at < function.end_byte
            and (call is None or self.of_library(m, call.child_by_field_name("function")) in builtin.WRITES_FIRST_ARGUMENT)
        }
        if not written:
            return ty
        options = ty[1] if ty[0] == "one of" else [ty]
        kept = [
            (*o[:2], {k: v for k, v in o[2].items() if None not in written and k not in written}) if o[0] == "obj" else o for o in options
        ]
        return _agreed([ty, *kept])

    def bound_in(self, m: Module, node: Any) -> dict[str, int | None]:
        """``_bound_names``, read once per node."""
        key = (m.path, node.type, node.start_byte, node.end_byte)
        if key not in self._bound:
            self._bound[key] = _bound_names(node)
        return self._bound[key]

    def scope_of(self, m: Module, name: Any) -> Any:
        """The nearest function, block, loop or catch around a name that declares it; None when the file or nothing does."""
        return self.scope_around(m, name, _text(name))

    def scope_around(self, m: Module, place: Any, name: str) -> Any:
        """The nearest one around a place that declares a name."""
        scope = place.parent
        while scope is not None and scope.type != "program":
            if name in self.bound_in(m, scope):
                return scope
            scope = scope.parent
        return None

    def is_nothing(self, m: Module, value: Any) -> bool:
        """``null``, or ``undefined`` where that is not a name the code declares."""
        if _text(value) != "undefined":
            return value.type == "null"
        return self.scope_of(m, value) is None and not any("undefined" in names for names in (m.decls, m.variables, m.imports))

    def variable_ty(self, m: Module, name: str) -> Any:
        key = (m.path, name)
        if key not in self._var_cache:
            if key in self._busy:
                return None
            self._busy.add(key)
            ann, value = m.variables.get(name, (None, None))
            ty = self.ty_from_annotation(m, ann) if ann is not None else None
            flow = self.flow(m, name, m.tree.root_node) if name in m.variables or name in m.taken else None
            if flow is not None:
                ty = _Walker(self, m).held(flow, flow.at_last())
            elif ty is None and value is not None:
                ty = _Walker(self, m).infer(value)
                if _has_object(ty) and ann is not None:
                    ty = None  # another object may take its place
                ty = self.after_writes(m, m.tree.root_node, name, ty)
            elif name in m.taken:
                pattern, value = m.taken[name]
                walker = _Walker(self, m)
                written = self.ty_from_annotation(m, pattern.parent.child_by_field_name("type"))
                ty = walker.destructured(pattern, written or walker.infer(value)).get(name)
            self._var_cache[key] = ty
            self._busy.discard(key)
        return self._var_cache[key]

    def value_ty(self, b: tuple | None) -> Any:
        """The type of a module-level binding used as a value."""
        if b is None:
            return None
        if b[0] in ("ns", "package"):
            return b
        _, m, name = b
        if name in m.variables:
            return self.variable_ty(m, name)
        if name in m.classes and not m.classes[name].shape:
            return ("static", m.classes[name])
        return None

    def return_ty(self, b: tuple | None, args: list[Any]) -> Any:
        if b is not None and b[0] == "package":
            return _then(b, "()")
        if b is None or b[0] != "local":
            return None
        _, m, name = b
        functions = self.functions_named(b)
        if any(f is None or f.child_by_field_name("return_type") is not None for _, f in functions):
            return self.returned(functions, args)
        return self.factory_ty(m, name)

    def factory_ty(self, m: Module, name: str) -> Any:
        """A function without a return annotation that returns an object literal (``return { batch, schedule }``)
        is a factory: ``x = f(); x.batch()`` links to the function ``batch`` that the member holds, not to ``f``.
        ``return {...} as T`` returns a T."""
        key = (m.path, "factory:" + name)
        if key in self._var_cache:
            return self._var_cache[key]
        self._var_cache[key] = None
        nid = m.decls.get(name)
        decl = self._decl_node(m, name)
        if decl is None or "generator" in decl.type:  # a call of a generator gives its iterator
            return None
        if not shows_its_body(decl):
            return None
        returned = returned_by(decl)
        objects: list[dict[str, Any]] = []
        others: list[Any] = []
        while returned:
            value = returned.pop()
            if (cast := _cast_type(value)) is not None:
                others.append(self.ty_from_annotation(m, cast))
                continue
            value = _unwrap(value)
            if value.type == "ternary_expression":
                returned += [value.child_by_field_name("consequence"), value.child_by_field_name("alternative")]
            elif value.type == "object":
                objects.append(self.object_members(m, value))
            elif not self.is_nothing(m, value):  # a call on nothing runs nothing
                others.append(None)
        if nid and objects:
            # Every object has to show the member: one without it may have another, from a spread or its prototype.
            shown = {name: [members.get(name) for members in objects] for name in objects[0]}
            others.append(("obj", nid, {name: held[0] for name, held in shown.items() if all(h == held[0] for h in held)}))
        ty = _agreed(others)
        self._var_cache[key] = ("promise", ty) if ty and any(c.type == "async" for c in decl.children) else ty
        return self._var_cache[key]

    def object_members(self, m: Module, obj: Any, infer: Callable[[Any], Any] = lambda value: None) -> dict[str, Any]:
        """Name -> function (its node id) or type of the members an object literal shows, None where that is not known.
        The last one of a name counts, and a spread or a computed name may replace any before it."""
        members: dict[str, Any] = {}
        for p in obj.named_children:
            if p.type == "comment":
                continue
            key = p if p.type == "shorthand_property_identifier" else p.child_by_field_name("key") or p.child_by_field_name("name")
            if key is None or key.type == "computed_property_name":
                members = dict.fromkeys(members)
            elif key is p:
                members[_text(p)] = self.member_function(m, p) or infer(p)
            elif any(c.type in ("get", "set") for c in p.children):
                members[_member_at(p)[1]] = None  # what a getter gives is not known
            else:
                value = _unwrap(p.child_by_field_name("value")) if p.type == "pair" else p
                written = p.type == "method_definition" or value.type in _FUNCTIONS
                if written:
                    members[_member_at(p)[1]] = m.members.get(_member_at(p))
                elif value.type == "object":
                    members[_member_at(p)[1]] = ("obj", (m.path, value.start_byte), self.object_members(m, value, infer))
                else:
                    members[_member_at(p)[1]] = self.member_function(m, value) or infer(value)
        return members

    def member_function(self, m: Module, value: Any) -> str | None:
        """The function a name in an object literal stands for: one declared around the object or one of a module."""
        if value.type not in ("identifier", "shorthand_property_identifier"):
            return None
        scope = self.scope_of(m, value)
        if scope is not None:
            line = self.bound_in(m, scope)[_text(value)]
            return None if line is None or _assigned_in(m, scope, _text(value)) else m.nested.get((line, _text(value)))
        b = self.bind_module_name(m, _text(value))
        return b[1].decls.get(b[2]) if b is not None and b[0] == "local" and b[2] in b[1].functions else None

    @staticmethod
    def _decl_node(m: Module, name: str) -> Any:
        for child in m.tree.root_node.children:
            d = child.child_by_field_name("declaration") if child.type == "export_statement" else child
            if d is None:
                continue
            if d.type in ("function_declaration", "generator_function_declaration") and _text(d.child_by_field_name("name")) == name:
                return d
            if d.type in ("lexical_declaration", "variable_declaration"):
                for v in d.named_children:
                    if v.type == "variable_declarator" and _text(v.child_by_field_name("name")) == name:
                        fn = _unwrap(v.child_by_field_name("value"))
                        return fn if fn is not None and fn.type in _FUNCTIONS else None
        return None

    # -- run -------------------------------------------------------------------------------------------------------

    def _add_typed_members(self, files: set[str] | None) -> None:
        """A field of a class, interface or object type whose declared type is a function type (``get!: Handler``) is a
        method of it, as is a method that an interface or an abstract class declares. The type may be declared in another
        file, so this runs once every file is parsed and before any call is traced."""
        from pipeline.ts_parser import declared_method

        for path in sorted(self.nodes_by_file):
            m = self.module(path) if files is None or path in files else None
            if m is None:
                continue
            for info in m.classes.values():
                owner_id = m.decls.get(info.name) if info.shape else info.node_id
                owner = self.graph.get_node(owner_id) if owner_id and info.typed else None
                if owner is None:
                    continue
                for name, member in info.typed.items():
                    if name in info.methods or self.typed_signatures(info, name) is None:
                        continue
                    node = declared_method(member, m.source, owner)
                    self.graph.add_node(node)
                    self.graph.remove_nodes({f"{node.id.rsplit(':', 1)[0]}:{NodeKind.FIELD}"})  # one symbol for it: it is no value
                    self.graph.add_edge(Edge(source_id=owner.id, target_id=node.id, type=EdgeType.DEFINES))
                    self.nodes_by_file[path].append(node)
                    info.methods[name] = node.id

    def run(self, files: set[str] | None = None) -> int:
        self._add_typed_members(files)
        added = 0
        for path in sorted(self.nodes_by_file):
            if files is not None and path not in files:
                continue
            if not any(n.kind == NodeKind.FILE for n in self.nodes_by_file[path]):
                continue
            m = self.module(path)
            if m is None:
                continue
            self.requests.file(path)
            self.loads.file(path, next(((n.metadata or {}).get("imports", ()) for n in self.nodes_by_file[path] if n.kind == NodeKind.FILE), ()))
            w = self._walk(m)
            self.given.exported(w)
            w.link_possible()
            for e in (*w.edges, *w.fields.edges(), *set_anew(self, ((n.id, self.class_of(n.id)) for n in w.own_classes()))):
                self.graph.add_edge(e)
            added += len(w.edges)
        added += self._link_module_values()
        self._link_constructors()
        link_dispatch(self.graph)
        self.given.finish()
        asked = {path: [[*question, answer] for question, answer in sorted(those.items())] for path, those in self._asked.items()}
        notes = {**self.requests.notes(), LOADS: self.loads.found, GIVEN: self.given.found, ASKED_OF_SETTINGS: asked}
        place_requests(self.graph, files, self.requests.found, notes)
        return added

    @overload
    def of_settings(self, path: str, question: Literal["package"], text: str) -> bool: ...

    @overload
    def of_settings(self, path: str, question: Literal["places", "sources"], text: str) -> list[str]: ...

    def of_settings(self, path: str, question: str, text: str) -> bool | list[str]:
        """An answer of the project's settings about a text in the file that is walked: noted, for an update to ask again."""
        answer = self.resolver.of_settings(question, text, path.removeprefix("frontend/"))
        self._asked.setdefault(path, {})[question, text] = answer
        return answer

    def _walk(self, m: Module) -> _Walker:
        self.walked.add(m.path)
        walker = _Walker(self, m)
        walker.run()
        return walker

    def _built(self, key: tuple[str, str]) -> list[_Use]:
        """What the value of a module-level name is made with. The graph keeps that for symbols only, so a file that an
        update leaves as it is gets walked for its other names; its own links are in the graph already."""
        m = self.module(key[0]) if key[0] not in self.walked else None
        if m is not None:
            reads, self.reads = self.reads, defaultdict(list)
            self._walk(m)
            self.reads = reads
        return self.built.get(key, [])

    def _link_module_values(self) -> int:
        """``const api = make()`` runs when the module loads, so the file calls ``make``. The value depends on ``make``
        all the same, and who reads ``api`` on the value: REFERENCES links api -> make (``built_by``) and user -> api.
        Where the value is no symbol (``export const { a } = make()``), its readers link to ``make`` themselves."""
        found: list[Edge] = []

        def link(user: str, used: dict[str, float], places: list[_Place], **more: Any) -> None:
            """One link to each symbol, with all the places of one name but those where the user calls it: a call has a link of its own.
            Of what a name is ``built_by``, none where the user calls it, too: these places do not name it."""
            for symbol, sure in used.items():
                calls = self.called.get((user, symbol))
                here = places if not calls else [] if more else [place for place in places if places_of(place)[0] not in calls]
                if user != symbol and here:
                    each = in_order(at for place in here for at in places_of(place)) if len(here) > 1 else []
                    metadata = {"language": "typescript", **here[0], **more, **({"places": each} if len(each) > 1 else {})}
                    confidence = 0.5 if self.is_guess(user, symbol) else sure
                    found.append(Edge(user, symbol, EdgeType.REFERENCES, confidence=confidence, metadata=metadata))

        for key in sorted(self.built):
            if (constant := self.constant(key)) is not None:
                uses: dict[tuple[str | tuple[str, str], float], list[_Place]] = defaultdict(list)
                for name, sure, place in self._built(key):
                    uses[name, sure].append(place)
                for (name, sure), places in uses.items():
                    symbols = self._symbols(name, sure)
                    link(constant, {s: c for s, c in symbols.items() if s in self.constants}, places)
                    link(constant, {s: c for s, c in symbols.items() if s not in self.constants}, places, built_by=True)
        for place, user, constant in self.used:
            link(user, {constant: 1.0}, [place])
        for (user, key), reads in self.reads.items():
            constant = self.constant(key)
            if used := {constant: 1.0} if constant is not None else self._symbols(key, 1.0):
                places = [_Place(call_line=read[1][0] + 1, call_at=_at(read)) for read in reads]
                link(user, used, places, **({} if constant is not None else {"built_by": True}))
        for e in found:
            self.graph.add_edge(e)
        return len(found)

    def constant(self, key: tuple[str, str]) -> str | None:
        """The Constant node of a module-level (file, name), if it has one."""
        m = self.module(key[0])
        node_id = m.decls.get(key[1]) if m is not None else None
        return node_id if node_id in self.constants else None

    def _made_with(self, key: tuple[str, str], seen: set) -> dict[str, float]:
        """The symbols the value of a module-level name is made with, through names that are no symbols."""
        seen.add(key)
        out: dict[str, float] = {}
        for used, sure, _ in self._built(key):
            for symbol, confidence in self._symbols(used, sure, seen).items():
                out[symbol] = max(confidence, out.get(symbol, 0.0))
        return out

    def _symbols(self, used: str | tuple[str, str], sure: float, seen: set | None = None) -> dict[str, float]:
        """A symbol that a value uses, or for a name that is none the symbols behind it; *seen*: the names on the way here."""
        if isinstance(used, str):
            return {used: sure}
        if (constant := self.constant(used)) is not None:
            return {constant: 1.0}
        if seen is None:  # read once, however often the name is used
            if used not in self.behind:
                self.behind[used] = self._made_with(used, set())
            return self.behind[used]
        return self._made_with(used, seen) if used not in seen else {}

    def kind_of(self, method: str) -> tuple[bool, str | None]:
        """Whether a method is called on its class and not on an object of it, and ``get`` or ``set`` for one that runs without a call."""
        node = self.graph.get_node(method)
        metadata = (node.metadata if node is not None else None) or {}
        return bool(metadata.get("is_static")), metadata.get("accessor")

    def _link_constructors(self) -> None:
        """A class that is constructed runs its own constructor or the nearest base's: one ``constructor_init`` link
        from the class to it, as for Python's ``__init__`` (pipeline/call_tracer.py). Derived again from every
        construction in the graph, since the last one may be gone from a file that is not the class's."""
        calls = [e for e in self.graph.get_edges(edge_type=EdgeType.CALLS) if (e.metadata or {}).get("language") == "typescript"]
        self.graph.remove_edges([e for e in calls if e.metadata.get("resolution_tier") == "constructor_init"])
        for class_id in sorted({e.target_id for e in calls if e.metadata.get("call_kind") in ("new", "super")}):
            c = self.class_of(class_id)
            found = self.method_of(c, "constructor") if c is not None else None
            if found is not None:
                metadata = {"resolution_tier": "constructor_init", "call_kind": "constructor", "language": "typescript"}
                self.graph.add_edge(Edge(source_id=class_id, target_id=found[1], type=EdgeType.CALLS, metadata=metadata))

    def given_to(self, m: Module) -> Any:
        """The type of what a component gets, by ``defineProps`` in its script."""
        if m.path not in self._given:
            self._given[m.path] = None  # one that needs itself is not known
            self._given[m.path] = given_to(_Walker(self, m))
        return self._given[m.path]

    def class_of(self, node_id: str) -> ClassInfo | None:
        """The class a graph node stands for, also one inside a function."""
        node = self.graph.get_node(node_id)
        m = self.module(node.file_path) if node is not None else None
        if node is None or m is None:
            return None
        if m.path not in self._class_nodes:
            self._class_nodes[m.path] = self.class_nodes(m)
        found = self._class_nodes[m.path].get(node_id)
        return found if found is None or isinstance(found, ClassInfo) else self.inner_class(m, found, node_id)

    @staticmethod
    def class_nodes(m: Module) -> dict[str, Any]:
        found: dict[str, Any] = {}
        stack = [m.tree.root_node]
        while stack:
            for c in stack.pop().named_children:
                named = _declaration(c) if c.type in _CLASSES else None
                if named is not None and (nid := m.nested.get((named.start_point[0] + 1, _text(named.child_by_field_name("name"))))):
                    found.setdefault(nid, c)
                stack.append(c)
        return found | {info.node_id: info for info in m.classes.values() if info.node_id is not None}

    def inner_class(self, m: Module, decl: Any, node_id: str) -> ClassInfo | None:
        info = self.class_info(m, decl)
        if info is not None:
            info.node_id = node_id
            info.methods = dict(m.methods.get(node_id[len(m.path) + 1 :].rsplit(":", 1)[0], {}))
        return info


def _names_own_parameter(ann: Any) -> bool:
    """Whether a type is, or has as a part, a type parameter; type arguments written at the call decide those."""
    stack = [ann] if ann is not None else []
    while stack:
        n = stack.pop()
        if n.type == "type_identifier" and _type_parameter(n) is not None:
            return True
        if n.type in ("type_annotation", "parenthesized_type", "union_type", "intersection_type"):
            stack += n.named_children
    return False


def _inferred_constraint(parameter: Any) -> Any:
    """What a type parameter of a signature extends: a callback passed for it is read as that. The parameter of an alias,
    interface or class stands for a type argument given elsewhere, so nothing is known of it."""
    owner = parameter.parent.parent
    signature = owner.type in _FUNCTIONS or owner.type in ("function_type", "method_signature", "function_signature", "call_signature")
    return parameter.child_by_field_name("constraint") if signature else None


def _type_parameter(ref: Any) -> Any:
    """The type parameter a type name stands for, declared by a signature or type around it."""
    name, node = _text(ref), ref.parent
    while node is not None:
        params = node.child_by_field_name("type_parameters")
        for p in params.named_children if params is not None else ():
            if _text(p.child_by_field_name("name")) == name:
                return p
        node = node.parent
    return None


def _ident(b: tuple) -> tuple:
    return b if b[0] == "package" else ("ns", b[1].path) if b[0] == "ns" else ("local", b[1].path, b[2])


def _then(value: tuple, step: str) -> tuple:
    """What a package gives, one step on: ``create``, then ``create()``, then ``create().get``."""
    _, specifier, way = value
    return ("package", specifier, way + step if step == "()" else step if way == "*" else f"{way}.{step}")


def _written_name(named: Any) -> Any:
    """The name at the end of ``save`` and ``a.save``; None for an expression that ends in none: ``(a || b)()``."""
    named = _unwrap(named)
    if named is not None and named.type == "member_expression":
        return named.child_by_field_name("property")
    return named if named is not None and named.type in _NAMES_OF_CALLS else None


def _cast(expr: Any) -> tuple[Any, Any]:
    """The value of ``x as T`` or ``<T>x``, and T; None for ``as const`` and ``as any``, which name no other type."""
    parts = list(expr.named_children)
    value, cast = (parts[0], parts[1:]) if expr.type == "as_expression" else (parts[-1], parts[0].named_children)
    return value, None if not cast or _text(cast[0]) in ("any", "const") else cast[0]


def _cast_type(expr: Any) -> Any:
    """The type a cast gives an expression, if one does."""
    while expr is not None and expr.type in _UNNAMED - _FUNCTIONS:
        if expr.type in ("as_expression", "type_assertion"):
            expr, cast = _cast(expr)
            if cast is not None:
                return cast
        else:
            expr = next(iter(expr.named_children), None)
    return None


def _member_at(member: Any) -> tuple[int, str]:
    """Line and name of a function written in an object literal."""
    key = member.child_by_field_name("key") or member.child_by_field_name("name")
    return member.start_point[0] + 1, _text(key).strip("'\"")


def _is_called(name: Any) -> bool:
    """Whether an expression is what a call, ``new``, a tag or a decorator runs."""
    whole, around = name, name.parent
    while around is not None and around.type in ("parenthesized_expression", "non_null_expression"):
        whole, around = around, around.parent
    if around is None:
        return False
    if around.type in ("jsx_opening_element", "jsx_closing_element", "jsx_self_closing_element", "decorator"):
        return True
    field = {"call_expression": "function", "new_expression": "constructor"}.get(around.type)
    return field is not None and around.child_by_field_name(field) == whole


def _returned(function: Any) -> list[Any]:
    """The values a function returns."""
    body = function.child_by_field_name("body")
    if body is None or body.type != "statement_block":
        return [body] if body is not None else []
    returned, stack = [], [body]
    while stack:
        for c in stack.pop().named_children:
            if c.type == "return_statement":
                returned += [r for r in c.named_children if r.type != "comment"][:1]
            elif c.type not in _FUNCTIONS and c.type not in _CLASSES:
                stack.append(c)
    return returned


def _taken(node: Node) -> tuple[Node | None, str] | None:
    """The object and the name of ``a.save`` and of ``a["save"]``; None for any other expression, also ``a[key]``."""
    if node.type == "member_expression":
        return node.child_by_field_name("object"), _text(node.child_by_field_name("property"))
    index = node.child_by_field_name("index") if node.type == "subscript_expression" else None
    name = _fixed_text(index) if index is not None else None
    return (node.child_by_field_name("object"), name) if name is not None else None


def _uses(member: Any) -> tuple[bool, ...]:
    """How code uses a member: False where it is read, True where it is written; ``a.size += 1`` and ``a.size++`` do both."""
    around = member.parent
    while around.type in ("parenthesized_expression", "non_null_expression", "as_expression", "satisfies_expression"):  # ``(a.size) = 3``
        member, around = around, around.parent
    if around.type in ("array_pattern", "object_pattern", "rest_pattern", "pair_pattern"):  # ``[a.size] = sizes``
        return (True,)
    if around.type in ("assignment_expression", "assignment_pattern", "for_in_statement") and around.child_by_field_name("left") == member:
        return (True,)
    if around.type == "augmented_assignment_expression" and around.child_by_field_name("left") == member:
        return (False, True)
    return (False, True) if around.type == "update_expression" else (False,)


def _is_require(value: Any) -> bool:
    return value is not None and value.type == "call_expression" and _text(value.child_by_field_name("function")) == "require"


def _require_spec(value: Any) -> str:
    args = value.child_by_field_name("arguments")
    return next((text for a in args.named_children if (text := _fixed_text(a)) is not None), "") if args is not None else ""


def _fixed_text(node: Node) -> str | None:
    """The text of a string, also of one in backticks without ``${..}``; None for anything else."""
    if node.type not in ("string", "template_string") or any(c.type == "template_substitution" for c in node.children):
        return None
    return _text(node).strip("'\"`")


def _bound_names(node: Any) -> dict[str, int | None]:
    """The names a function, a block, a loop or a catch declares for itself; with the line of the function where a block
    gives the name to one."""
    lines: dict[str, list[int]] = defaultdict(list)
    for c in node.named_children if node.type == "statement_block" else ():
        for d in c.named_children if c.type == "lexical_declaration" else [c] if c.type in _DECLARATIONS else ():
            value = _unwrap(d.child_by_field_name("value")) if d.type == "variable_declarator" else d
            if value is not None and value.type in _FUNCTIONS:
                lines[_text(d.child_by_field_name("name"))].append(d.start_point[0] + 1)
    return {name: lines[name][0] if len(lines[name]) == 1 else None for name in names_bound_by(node)}


def _whose_this(this: Any) -> tuple[Any, Any]:
    """The function that gives ``this`` its meaning, or the file, and the object literal that this function is a method of."""
    function = _function_around(this)
    while function.type == "arrow_function":
        function = _function_around(function)
    member = function.parent if function.type == "function_expression" else function
    holder = member.parent if member is not None and member.type in ("pair", "method_definition") else None
    return function, holder if holder is not None and holder.type == "object" else None


def _overloads(m: Module, functions: list[Any]) -> list[tuple[Module, Any]]:
    """A function with overloads is seen through them; its own signature is hidden."""
    return [(m, f) for f in functions if f.type in ("method_signature", "function_signature")] or [(m, f) for f in functions]


def _arguments(call: Any) -> list[Any]:
    args = call.child_by_field_name("arguments")
    return [a for a in args.named_children if a.type != "comment"] if args is not None else []


def _declaration(value: Any) -> Any:
    """The declaration a class or function is given its name by: its own, or its variable's."""
    holder = value.parent
    while holder is not None and holder.type in _UNNAMED:
        holder = holder.parent
    return holder if holder is not None and holder.type == "variable_declarator" else value


def _set_on_this(body: Any) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}

    def put(target: Any, value: Any) -> None:
        target = _unwrap(target)
        if target is not None and target.type in ("member_expression", "subscript_expression"):
            index = target.child_by_field_name("index")  # ``this["store"]``
            name = _text(target.child_by_field_name("property")) if index is None else _fixed_text(index)
            if name is not None and _text(_unwrap(target.child_by_field_name("object"))) == "this":
                out.setdefault(name, []).append(value)
        elif target is not None and target.type.endswith("_pattern"):
            for part in target.named_children:
                put(part, None)

    # ``this`` of a method and of the arrow functions in it is the object; of any other function, and of a static member, it is not
    todo = [member for member in body.named_children if not any(c.type == "static" for c in member.children)]
    while todo:
        for c in todo.pop().named_children:
            if c.type in _ASSIGNS:
                value = c.child_by_field_name("right")
                while value is not None and value.type == "assignment_expression":  # ``this.a = this.b = made``
                    value = value.child_by_field_name("right")
                put(c.child_by_field_name("left"), value)
            if c.type not in _CLASSES and (c.type not in _FUNCTIONS or c.type == "arrow_function"):
                todo.append(c)
    return out


def _assigned_in(m: Module, scope: Any, name: str) -> bool:
    """Whether code in a part of the file assigns a name."""
    return any(scope.start_byte <= at < scope.end_byte for at in m.assigned.get(name, ()))


def _function_around(node: Any) -> Any:
    """The function a node is written in, or its file."""
    node = node.parent
    while node.parent is not None and node.type not in _FUNCTIONS:
        node = node.parent
    return node


def _member_written(left: Any) -> tuple[str, str | None] | None:
    """``("x", "a")`` for ``x.a = 1`` and ``x.a.b = 1``; no member where it may be any: ``x[key] = 1``."""
    target, member = _unwrap(left), None
    if target is None or target.type not in _MEMBERS:
        return None
    while target is not None and target.type in _MEMBERS:
        member = _text(target.child_by_field_name("property")) or None
        target = _unwrap(target.child_by_field_name("object"))
    return (_text(target), member) if target is not None and target.type in ("identifier", "this") else None


def _agreed(types: list[Any]) -> Any:
    """The type every candidate gives, ``("one of", types)`` when they give different ones or some cannot be read, or
    None when none can. One that is only nothing says nothing."""
    if _NOTHING in types:
        types = [t for t in types if t != _NOTHING]
        if not types:
            return _NOTHING
    if not any(types):
        return None
    options: list[Any] = []
    for ty in (t or _UNKNOWN for t in types):
        options += [o for o in (ty[1] if ty[0] == "one of" else [ty]) if o not in options]
    return options[0] if len(options) == 1 else ("one of", options)


def _has_object(ty: Any) -> bool:
    """Whether a type stands for the very object an expression makes, not for all values of a declared type."""
    return bool(ty) and (ty[0] == "obj" or (ty[0] == "one of" and any(o[0] == "obj" for o in ty[1])))


def _is_rest(parameter: Any) -> bool:
    pattern = parameter.child_by_field_name("pattern")
    return pattern is not None and pattern.type == "rest_pattern"


def _is_required(parameter: Any) -> bool:
    return parameter.type == "required_parameter" and not _is_rest(parameter) and parameter.child_by_field_name("value") is None


def _rest_elements(parameter: Any) -> list[Any] | None:
    """The elements of a rest parameter's tuple type; None when its type is no tuple."""
    ann = parameter.child_by_field_name("type")
    ann = next((c for c in ann.named_children if c.type != "comment"), None) if ann is not None else None
    return [c for c in ann.named_children if c.type != "comment"] if ann is not None and ann.type == "tuple_type" else None


def _takes_count(function: Any, count: int) -> bool:
    """Whether a signature can be called with *count* arguments, if none of its types takes ``void``."""
    params = _parameters(function)
    least, most = sum(1 for p in params if _is_required(p)), float(len(params))
    if params and _is_rest(params[-1]):
        elements = _rest_elements(params[-1])
        most = float("inf") if elements is None or any(e.type == "rest_type" for e in elements) else most - 1 + len(elements)
        least += sum(1 for e in elements or () if e.type not in ("rest_type", "optional_type", "optional_parameter"))
    return least <= count <= most


def _parameter_type(function: Any, index: int) -> Any:
    """The declared type of argument *index*: a parameter's, or an element of the rest parameter's array or tuple."""
    params = _parameters(function)
    if index < len(params) and not _is_rest(params[index]):
        return params[index].child_by_field_name("type")
    if not params or not _is_rest(params[-1]):
        return None
    array = _array_element(params[-1].child_by_field_name("type"))
    if array is not None:
        return array
    elements = _rest_elements(params[-1]) or []
    at = index - len(params) + 1
    open_at = next((i for i, e in enumerate(elements) if e.type == "rest_type"), len(elements))
    if at < open_at:
        return elements[at].child_by_field_name("type") or elements[at]
    return _array_element(elements[-1]) if open_at == len(elements) - 1 else None  # ``[A, ...B[]]``: a B from there on


def _joined_types(ann: Node) -> list[Node]:
    """``A``, ``B`` and ``C`` of ``A & (B & C)``."""
    if ann.type not in ("intersection_type", "parenthesized_type"):
        return [ann]
    return [part for c in ann.named_children if c.type != "comment" for part in _joined_types(c)]


def _array_element(ann: Any) -> Any:
    """``T`` where a type annotation or a rest element holds ``T[]``."""
    array = next((c for c in ann.named_children if c.type == "array_type"), None) if ann is not None else None
    return array.named_children[0] if array is not None else None


def _accepts(tr: TsCallTracer, m: Module, function: Any, args: list[Any]) -> bool:
    """False when a signature surely cannot take these arguments: too few or too many, or a function or literal where its
    type takes none."""
    if function is None or any(a.type == "spread_element" for a in args):
        return True
    params = _parameters(function)
    given = len(args)
    # An argument at the end can be left out where the type takes ``void``.
    while not _takes_count(function, given) and given < len(params) and tr.takes_void(m, _parameter_type(function, given)) is not False:
        given += 1
    return _takes_count(function, given) and all(tr.takes(m, _parameter_type(function, i), a) is not False for i, a in enumerate(args))


def _names_one(declaration: Any) -> bool:
    """Whether a declarator or parameter binds one name and not the parts of a value."""
    name = declaration.child_by_field_name("name") or declaration.child_by_field_name("pattern")
    return name is not None and name.type == "identifier"


def _same_place(pattern: Any, name: str, values: Any) -> Any:
    """The value of a written list that a name of ``[x, y]`` takes; None when a spread or a default may give another."""
    place = 0
    for c in pattern.children:
        if c.type == "identifier" and _text(c) == name:
            break
        place += c.type == ","
    else:
        return None
    for c in values.children:
        if c.type == "spread_element" or place < 0:
            return None
        if place == 0 and c.is_named and c.type != "comment":
            return c
        place -= c.type == ","
    return None


class _Around:
    """The names that the functions and blocks around a place bind, each found when it is asked for."""

    def __init__(self, walker: _Walker, place: Any) -> None:
        self.walker, self.place = walker, place

    def __contains__(self, name: str) -> bool:
        return self.walker.tr.scope_around(self.walker.m, self.place, name) is not None

    def __getitem__(self, name: str) -> Any:
        walker = self.walker
        scope = walker.tr.scope_around(walker.m, self.place, name)
        found = walker.enter(scope).get(name, _UNKNOWN)
        if found is not _UNKNOWN or walker.tr.flow(walker.m, name, scope) is not None:
            return found
        declarations = walker.tr.variable(walker.m, name, scope).declarations
        declarator = next((d for d in declarations if d.type == "variable_declarator"), None)
        return (walker.of_declarator(declarator, name) if declarator is not None else None) or _UNKNOWN


class _Walker:
    """One file: walks every statement, keeps scopes and the class stack, and emits edges."""

    def __init__(self, tracer: TsCallTracer, m: Module, cls: ClassInfo | None = None) -> None:
        self.tr = tracer
        self.m = m
        self.scopes: list[dict[str, Any] | _Around] = []  # innermost last: one per function and per block
        self.functions = 0  # how many functions the walk is inside
        self.classes: list[ClassInfo | None] = [cls] if cls is not None else []
        self.pending: dict[tuple[int, int], list[Any]] = {}
        self.apart: dict[int, Any] = {}  # node of the pattern of a parameter -> the type of what it takes apart
        self.edges: list[Edge] = []
        self.names: list[str | None] = []  # constants whose name the current call uses for the function they hold
        self.possible: list[tuple[_Place, str, str]] = []  # (where, caller, target) where only the compiler can choose
        source = m.source if m.code is None else m.code.file
        self.lines = None if source.isascii() else source.split(b"\n")
        spans = []
        for n in tracer.nodes_by_file.get(m.path, ()):
            if n.kind in _SPAN_KINDS and n.start_line and (n.metadata or {}).get("handed") is None:  # that one is found by its place
                spans.append((n.start_line, n.end_line or n.start_line, n.id))
        self.spans = spans
        self.outside = m.component or f"{m.path}:{Path(m.path).name}:File"  # whose code that is which stands in no other symbol
        self.fields = FieldUses(self)
        self.kinds = {n.id: n.kind for n in tracer.nodes_by_file.get(m.path, ())}
        self._owner_cache: dict[tuple[int, bool], str] = {}
        self.functions_at = {
            (n.start_line, n.name): n.id
            for n in tracer.nodes_by_file.get(m.path, ())
            if n.kind in _SPAN_KINDS - {NodeKind.CLASS} and not (n.metadata or {}).get("member")
        }
        self.holders: list[str] = []  # the symbols of the functions the walk is inside, innermost last
        self.building: set[str] = set()  # the module-level names whose value the walk is in
        self._bound: dict[tuple[str, str], tuple | None] = {}  # (name, member of a namespace or "") -> its binding
        self.entered_scopes: dict[int, dict[str, Any]] = {}  # those that a value around which the walk is not stands in
        self.classes_at: dict[int, ClassInfo | None] = {}
        self.given: dict[int, Any] = {}  # node of a value or declaration -> the type it gives a variable
        self.this_round: dict[int, Any] = {}  # the same, while one of them needs itself
        self.last_round: dict[int, Any] = {}
        self.open: set[int] = set()
        self.is_circle = False

    # -- owners and edges ------------------------------------------------------------------------------------------

    def owner(self, line: int) -> str:
        """Innermost symbol around ``line``. Top-level initialiser code (``export const x = new C()``, outside any
        function) belongs to the module: it runs at import time, so the File node is its caller."""
        if self.holders:
            return self.holders[-1]
        key = (line, bool(self.functions))
        if key not in self._owner_cache:
            best = None
            for s, e, nid in self.spans:
                if s <= line <= e and (best is None or (e - s) < (best[1] - best[0])):
                    best = (s, e, nid)
            nid = best[2] if best else self.outside
            if not self.functions and self.kinds.get(nid) == NodeKind.CONSTANT:
                nid = self.outside
            self._owner_cache[key] = nid
        return self._owner_cache[key]

    def line_of(self, site: Any) -> int:
        """The line a call starts on, without an operator that the grammar puts inside it."""
        while self.m.prefixed and site.type in POSTFIX:
            site = self.callee(site) if site.type == "call_expression" else site.named_children[0]
        return self.written_at(site)[0] + 1

    def written_at(self, node: Any) -> tuple[int, int]:
        """Line and column of the file, both from 0 and the column in bytes, where something begins."""
        return (node.start_point.row, node.start_point.column) if self.m.code is None else self.m.code.written_at(node.start_byte)

    def place(self, site: Any, named: Any) -> _Place:
        """The line on which a call or use starts, and where the name of what it calls is written: line and column, in characters."""
        place: _Place = {"call_line": self.line_of(site)}
        if (name := _written_name(named)) is not None:
            place["call_at"] = _at((self.lines, self.written_at(name)))
        return place

    def edge(self, site: Any, named: Any, target: str | None, tier: str, kind: str, etype: EdgeType = EdgeType.CALLS) -> None:
        """One link for one call; *named*: what is called, as it is written."""
        if target is None:
            return
        place = self.place(site, named)
        caller = self.owner(place["call_line"])
        for built in self.building:
            self.tr.built[self.m.path, built].append((target, 0.8 if tier == "receiver_method" else 1.0, place))
        if self.names:
            self.tr.used += [(place, caller, name) for name in self.names if name is not None]
        if caller == target:
            return
        self.tr.called[caller, target] += places_of(place)
        conf = 0.8 if tier == "receiver_method" else 1.0
        if self.tr.is_guess(caller, target):
            conf, kind = 0.5, "possible"
        self.edges.append(
            Edge(
                source_id=caller,
                target_id=target,
                type=etype,
                confidence=conf,
                metadata={"resolution_tier": tier, **place, "call_kind": kind, "language": "typescript"},
            )
        )
        self.tr.stats[f"{kind}:{tier}"] += 1

    def _tier(self, mod: Module) -> str:
        return "same_file" if mod is self.m else "import_resolved"

    def node_of(self, b: tuple | None) -> tuple[str | None, str]:
        """(graph node id, tier) of a module-level binding."""
        if b is None or b[0] != "local":
            return None, ""
        held = self.tr.held_by(b)
        if held is not b:
            self.names.append(b[1].decls.get(b[2]))
        _, mod, name = held
        nid = mod.decls.get(name)
        return nid, self._tier(mod)

    # -- traversal -------------------------------------------------------------------------------------------------

    def run(self) -> None:
        for name, body in self.m.types.items():
            if body is not None and body.parent.type == "interface_declaration":
                self.link_bases(body.parent, self.m.decls.get(name), {})
        for child in self.m.tree.root_node.children:
            if child.type not in ("ERROR", "import_statement"):
                self.walk(child, 0)

    def store_of(self, name: Any) -> tuple | None:
        """Svelte: ``$items`` is what the store ``items`` holds."""
        text = _text(name)
        if not text.startswith("$") or len(text) < 2 or not is_svelte(self.m.path) or self.tr.bind_module_name(self.m, text) is not None:
            return None
        return self.tr.bind_module_name(self.m, text[1:])

    def given_back(self, function: Any) -> Any:
        """The type of what a function gives back: the written one, or that of each value that it returns."""
        if function.child_by_field_name("return_type") is not None:
            return self.tr.returned([(self.m, function)], [])
        return _agreed([self.infer_there(value) for value in map(_unwrap, _returned(function)) if value is not None])

    def in_markup(self, node: Any) -> bool:
        return self.m.code is not None and self.m.code.markup[0] <= node.start_byte < self.m.code.markup[1]


    def link_bases(self, declaration: Any, node_id: str | None, methods: dict[str, str]) -> None:
        """EXTENDS and IMPLEMENTS from a class or interface to each one of the project that its head names, and IMPLEMENTS from each of
        its *methods* to the one of theirs that it takes the place of. A base that is none of the project's is noted on the class:
        its code may call these methods, and no line of the project shows it."""
        outside: list[dict[str, str]] = []
        for clause in (c for h in declaration.named_children for c in (h.named_children if h.type == "class_heritage" else [h])):
            kind = _BASES.get(clause.type)
            if kind is None or node_id is None:
                continue
            for base in clause.named_children:
                if base.type in ("type_arguments", "comment"):
                    continue
                name = base.child_by_field_name("name") if base.type == "generic_type" else base
                if (local := self.lookup(_text(name))) is not None:
                    c = local[1] if local[0] == "static" else None
                    target = c.node_id if c is not None else None
                else:
                    b = self.tr.bind_reference(self.m, name) or self.tr.whole_module(self.m, name)
                    held = self.tr.held_by(b) if b is not None else None
                    c = held[1].classes.get(held[2]) if held is not None else None
                    target = held[1].decls.get(held[2]) if held is not None else None
                used = self.tr.graph.get_node(target) if target not in (None, node_id) else None
                if used is None or used.kind not in _CAN_BE_BASE:
                    if c is None and target != node_id:
                        outside.append(self.tr.outside_name(self.m, name, is_local=local is not None))
                    continue
                metadata = {"is_direct": True, "language": "typescript"}
                self.edges.append(Edge(source_id=node_id, target_id=used.id, type=kind, metadata=metadata))
                for method, own in methods.items() if c is not None else ():
                    replaced = self.tr.method_of(c, method) if c is not None and method != "constructor" else None
                    if replaced is not None and self.tr.kind_of(own) == self.tr.kind_of(replaced[1]):
                        has_code = any(f.child_by_field_name("body") is not None for f in replaced[0].functions.get(method, ()))
                        more = {**metadata, **({"replaces_code": True} if has_code else {})}
                        self.edges.append(Edge(own, replaced[1], EdgeType.IMPLEMENTS, confidence=TAKES_PLACE, metadata=more))
                    elif c is not None and self.is_asked_for(c, own):
                        found = {**self.place(name, name), "language": "typescript", "asked_for": used.id}
                        self.edges.append(Edge(source_id=node_id, target_id=own, type=EdgeType.REFERENCES, metadata=found))
        if node_id is not None and (node := self.tr.graph.get_node(node_id)) is not None:
            kept = {key: held for key, held in (node.metadata or {}).items() if key != OUTSIDE_BASES}
            node.metadata = {**kept, OUTSIDE_BASES: outside} if outside else kept

    def is_asked_for(self, base: ClassInfo, method: str) -> bool:
        """Whether a getter or setter stands for a field that a base declares, ``interface HasSize { size: number }``: whoever has the
        base reads the field, and runs it. The class that says so has to have it."""
        node = self.tr.graph.get_node(method)
        if node is None or "accessor" not in (node.metadata or {}):
            return False
        return any(node.name in k.fields or node.name in k.typed for k in self.tr._chain(base, node.name))

    def lookup(self, name: str) -> Any:
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        return None

    def block_scope(self, block: Any) -> dict[str, Any]:
        """The names a block binds for itself; its functions and classes are known in all of it (hoisting)."""
        scope: dict[str, Any] = dict.fromkeys(_block_names(block), _UNKNOWN)
        for c in block.named_children:
            if c.type in _DECLARATIONS:
                definitions = [(c, c)]
            elif c.type == "lexical_declaration" and any(k.type == "const" for k in c.children):
                definitions = [(d, _unwrap(d.child_by_field_name("value"))) for d in c.named_children if d.type == "variable_declarator"]
            else:
                continue
            for d, value in definitions:
                name = _text(d.child_by_field_name("name"))
                nid = self.m.nested.get((d.start_point[0] + 1, name))
                if nid is None or value is None:
                    continue
                if value.type in _CLASSES and (info := self.tr.inner_class(self.m, value, nid)) is not None:
                    scope[name] = ("static", info)
                elif value.type in _FUNCTIONS:
                    scope[name] = ("function", nid, value)
        return scope

    def bind(self, name: str, ty: Any) -> None:
        """Give a declared name its type, in the scope that declares it."""
        scope = next((s for s in reversed(self.scopes) if name in s), self.scopes[-1])
        if isinstance(scope, dict):  # not `_Around`, which finds the names of a place by itself
            scope[name] = ty

    def declared(self, declarator: Any) -> dict[str, Any]:
        """The type that a declaration inside a function or file gives each of its names."""
        name, value, ann = (declarator.child_by_field_name(part) for part in ("name", "value", "type"))
        if name is None or name.type not in ("identifier", "object_pattern"):
            return {}
        ty = self.tr.ty_from_annotation(self.m, ann) if ann is not None else None
        if ty is None and value is not None:
            ty = self.infer(value)
            if _has_object(ty) and ann is not None:
                ty = None  # another object may take its place
            ty = self.tr.after_writes(self.m, _function_around(declarator), _text(name), ty)
        return {_text(name): ty} if name.type == "identifier" else self.destructured(name, ty) if ty else {}

    # -- variables that change -------------------------------------------------------------------------------------

    def here(self, name: Any) -> Any:
        """What a name that a function or a block binds stands for at the place that reads it; None for one of the file."""
        local = self.lookup(_text(name))
        if local is None or _text(name) not in self.m.assigned:
            return local  # it keeps what its declaration gives it
        scope = self.tr.scope_of(self.m, name)
        flow = self.tr.flow(self.m, _text(name), scope) if scope is not None else None
        found = flow.at(name) if flow is not None else None
        return local if flow is None or found is None else self.held(flow, found) or _UNKNOWN

    @staticmethod
    def or_another(ty: Any) -> Any:
        """This type, or one that nobody knows."""
        return _agreed([ty, None])

    def of_file(self, name: Any) -> Any:
        """The type of a name that is not bound around the place that reads it."""
        bound = self.tr.bind_module_name(self.m, _text(name))
        if bound is not None and bound[0] == "local" and bound[1] is self.m and (bound[2] in self.m.variables or bound[2] in self.m.taken):
            flow = self.tr.flow(self.m, bound[2], self.m.tree.root_node)
            if flow is not None and (found := flow.at(name)) is not None:
                return self.held(flow, found)
        return self.tr.value_ty(bound)

    def held(self, flow: Flow, values: frozenset[Held]) -> Any:
        """The type of a variable that holds one of these. A written type counts as it does everywhere; without one, TypeScript lets
        only what fits the first value take its place."""
        written = next((d.child_by_field_name("type") for d in flow.declarations if _names_one(d)), None)
        declared = self.tr.ty_from_annotation(self.m, written) if written is not None else None
        if declared is not None and declared[0] != "one of":
            return declared
        types = []
        for value in sorted(values, key=lambda v: (v.node.start_byte if v.node is not None else -1, v.how)):
            ty = self.gives(flow, value)
            if ty is None and written is None:
                ty = self.first_type(flow)
                if value.how != "set" or self.is_untyped(value.node):
                    types.append(None)  # that one, or anything
            types.append(("held", ty[1]) if ty is not None and ty[0] == "function" else ty or declared)
        around = flow.scope if flow.scope.type in _FUNCTIONS or flow.scope.parent is None else _function_around(flow.scope)
        return self.tr.after_writes(self.m, around, flow.name, _agreed(types))

    def first_type(self, flow: Flow) -> Any:
        """The type that TypeScript gives a variable for its first value."""
        first = next((d for d in flow.declarations if d.type == "variable_declarator"), None)
        if first is None or first.child_by_field_name("value") is None or not self.m.typed:
            return None
        ty = self.gives(flow, Held("declared", first))
        return ty if ty is not None and all(option[0] in _OF_A_TYPE for option in (ty[1] if ty[0] == "one of" else [ty])) else None

    def is_untyped(self, value: Any) -> bool:
        """Whether a value is one that TypeScript checks nothing of: ``x as any``, or a parameter without a type."""
        cast, value = _cast_type(value), _unwrap(value)
        scope = self.tr.scope_of(self.m, value) if cast is None and value.type == "identifier" else None
        for p in _parameters(scope) if scope is not None and scope.type in _FUNCTIONS else ():
            if _text(p.child_by_field_name("pattern") or p) == _text(value):
                cast = p.child_by_field_name("type")
                return cast is None or _text(cast).lstrip(": ") == "any"
        return cast is not None and _text(cast) == "any"

    def gives(self, flow: Flow, value: Held) -> Any:
        """The type of one thing that a variable can hold."""
        node = value.node
        if value.how == "nothing":
            return _NOTHING
        if value.how == "own":
            ty = self.enter(flow.scope).get(flow.name)
            return None if ty is _UNKNOWN else ty
        if value.how == "changed" or node is None:
            return None
        if value.how == "declared":
            return self.of_declarator(node, flow.name)
        given = node if value.how == "set" else node.child_by_field_name("right")
        pattern = _unwrap(node.child_by_field_name("left")) if value.how == "taken" else None
        if pattern is not None and pattern.type == "array_pattern" and _unwrap(given).type == "array":  # ``[x, y] = [y, x]``
            given, pattern = _same_place(pattern, flow.name, _unwrap(given)), None
        if given is None:
            return None
        ty = self.settled(given.id, lambda: self.standing_at(given, lambda: self.infer(given)))
        if pattern is not None and ty is not None and ty != _NOTHING:
            return ty[1] if pattern.type == "array_pattern" and ty[0] == "elem" else self.destructured(pattern, ty).get(flow.name)
        return _NOTHING if ty is None and self.tr.is_nothing(self.m, _unwrap(given)) else ty

    def of_declarator(self, declarator: Any, name: str) -> Any:
        """The type that a declaration, wherever it stands, gives one of its names."""
        value = _unwrap(declarator.child_by_field_name("value"))
        if value is not None and self.tr.is_nothing(self.m, value):
            return _NOTHING
        types = self.settled(declarator.id, lambda: self.standing_at(declarator, lambda: self.declared(declarator)))
        return types.get(name) if isinstance(types, dict) else types

    def settled(self, key: int, compute: Callable[[], Any]) -> Any:
        """The type *compute* finds. Where values need one another in a circle, all of them are found again with the types of the
        round before, until none changes."""
        for known in (self.given, self.this_round):
            if key in known:
                return known[key]
        if key in self.open:
            self.is_circle = True
            return self.last_round.get(key, _NOTHING)
        if len(self.open) >= _MAX_OPEN:
            return None
        is_first = not self.open
        self.open.add(key)
        for _ in range(_MAX_ROUNDS if is_first else 1):
            if is_first:
                self.this_round, self.is_circle = {}, False
            ty = self.this_round[key] = compute()
            if not is_first or not self.is_circle or self.this_round == self.last_round:
                break
            self.last_round = self.this_round
        else:
            self.this_round = dict.fromkeys(self.this_round)
        self.open.discard(key)
        if is_first:
            self.given.update({k: None if v == _NOTHING else v for k, v in self.this_round.items()})
            self.this_round, self.last_round = {}, {}
            return self.given[key]
        return ty

    def standing_at(self, node: Any, compute: Callable[[], Any]) -> Any:
        """What *compute* finds with the names that are known where a node is written."""
        before = self.scopes, self.classes
        self.scopes, self.classes = [_Around(self, node)], [self.class_at(node)]
        try:
            return compute()
        finally:
            self.scopes, self.classes = before

    def infer_there(self, value: Any) -> Any:
        """The type of a value, with the names that are known where it is written."""
        ty = self.standing_at(value, lambda: self.infer(value))
        return ("held", ty[1]) if ty is not None and ty[0] == "function" else ty

    def class_at(self, place: Any) -> ClassInfo | None:
        """The class that a place is written in."""
        node = place.parent
        while node is not None and node.type not in _CLASSES:
            node = node.parent
        if node is not None and node.id not in self.classes_at:
            name, around = _text(node.child_by_field_name("name")), _Around(self, node)
            local = around[name] if name in around else None
            known = self.m.classes.get(name) if local is None else local[1] if local[0] == "static" else None
            self.classes_at[node.id] = known or self.tr.class_info(self.m, node)
        return self.classes_at[node.id] if node is not None else None

    def enter(self, scope: Any) -> dict[str, Any]:
        """The names a function, block, loop or ``catch`` binds, wherever it stands."""
        if scope.id not in self.entered_scopes:
            self.entered_scopes[scope.id] = {}  # for a parameter that needs itself
            self.entered_scopes[scope.id] = self.standing_at(scope, lambda: self._enter(scope))
        return self.entered_scopes[scope.id]

    def _enter(self, scope: Any) -> dict[str, Any]:
        if scope.type == "class":
            return self.own_name(scope, self.tr.class_info(self.m, scope))
        names = {**self.own_name(scope), **self.parameter_scope(scope)} if scope.type in _FUNCTIONS else self.entered(scope)
        if scope.type == "for_in_statement" and (element := self.element(scope)) is not None:
            names[_text(scope.child_by_field_name("left"))] = element
        return names

    def element(self, loop: Any) -> Any:
        """The type of ``x`` in ``for (const x of list)``."""
        left, right = loop.child_by_field_name("left"), loop.child_by_field_name("right")
        if left is None or right is None or left.type != "identifier" or not any(c.type == "of" for c in loop.children):
            return None
        ty = self.infer(right) if loop.child_by_field_name("kind") is not None else None
        return ty[1] if ty and ty[0] in ("elem", "map") else None

    def entered(self, block: Any) -> dict[str, Any]:
        """The scope of a block, a loop or a ``catch``."""
        scope = self.block_scope(block)
        if block.type == "catch_clause" or (block.type == "for_in_statement" and block.child_by_field_name("kind") is not None):
            names: set[str] = set()
            _pattern_names(block.child_by_field_name("left" if block.type == "for_in_statement" else "parameter"), names)
            scope.update(dict.fromkeys(names, _UNKNOWN))
        return scope

    def walk(self, node: Any, depth: int) -> None:
        if depth > _MAX_DEPTH or node.type == "ERROR":
            return
        if node.type in _BLOCKS:
            self.scopes.append(self.entered(node))
            try:
                self.visit(node, depth)
            finally:
                self.scopes.pop()
        else:
            self.visit(node, depth)

    def used_member(self, node: Any) -> None:
        """``a.name`` and ``a["name"]`` that are not called: a getter runs when it is read, and a setter when it is written. A method
        or function that is handed on, ``run(this.save.bind(this))``, is used there. Any other member is a field that is read or set."""
        taken = _taken(node)
        if taken is None or _is_called(node):
            return
        holder = _text(taken[0])
        by_other_name = holder in self.m.imports and self.m.imports[holder][1] == "*"  # ``export { check as verify }``: ``all.verify``
        if by_other_name or taken[1] in self.tr.used_uncalled:
            target, tier = self._resolved(node) if node.type == "member_expression" else self.member(self.infer(taken[0]), taken[1])
            if target is not None:
                self.used_without_a_call(node, target, tier, _uses(node))
                return
        if taken[1] in self.tr.fields:
            self.fields.member(node, *taken)

    def taken_apart(self, pattern: Any) -> None:
        """``const { size } = box`` and ``({ size }: Box) => size`` read ``box.size``."""
        keys = [part.child_by_field_name("key") or part.child_by_field_name("left") or part for part in pattern.named_children]
        named = {name: key for key in keys if (name := _text(key) if key.type in _TAKEN_NAMES else _fixed_text(key)) is not None}
        names = {name: key for name, key in named.items() if name in self.tr.used_uncalled or name in self.tr.fields}
        ty = self.of_pattern(pattern) if names else None
        for name, key in names.items() if ty is not None else ():
            target, tier = self.member(ty, name)
            if target is not None:
                self.used_without_a_call(key, target, tier, (False,))
            else:
                self.fields.taken(key, ty, name)

    def of_pattern(self, pattern: Any) -> Any:
        """The type of what a pattern takes apart, also of one inside another: ``{ first: { size } }``, ``[{ size }]``."""
        around = pattern.parent
        if around.type == "assignment_pattern" and around.parent.type != "formal_parameters":  # ``{ first: { size } = none }``
            pattern, around = around, around.parent
        if around.type == "pair_pattern":
            whole = self.of_pattern(around.parent)
            return self.member_ty(whole, _text(around.child_by_field_name("key"))) if whole is not None else None
        if around.type == "array_pattern":
            whole = self.of_pattern(around)
            return whole[1] if whole is not None and whole[0] == "elem" else None
        written, value = around.child_by_field_name("type"), around.child_by_field_name("right") or around.child_by_field_name("value")
        ty = self.apart.get(pattern.id) or (self.tr.ty_from_annotation(self.m, written) if written is not None else None)
        if ty is None and value is not None and around.type in _HANDS_OVER:
            ty = self.infer(value)
            if around.type == "for_in_statement":
                ty = ty[1] if ty is not None and ty[0] in ("elem", "map") else None
        return ty

    def used_without_a_call(self, node: Any, target: str | None, tier: str, uses: tuple[bool, ...]) -> None:
        """*uses*: as `_uses` gives them, False for each time it is read and True for each time it is written."""
        used = self.tr.graph.get_node(target) if target is not None else None
        if used is None or used.kind not in (NodeKind.METHOD, NodeKind.FUNCTION) or used.name == "constructor":
            return  # ``box.constructor`` is the class
        meta = used.metadata or {}
        if "accessor" not in meta:
            if False in uses:  # ``b.save = other`` puts another one there and runs none
                self.hand_on(node, used.id)
            return
        for written in uses:
            self.edge(node, node, self.tr.of_that_name(used.id, static=bool(meta.get("is_static")), written=written), tier, "accessor")

    def hand_on(self, named: Any, function: str) -> None:
        """Code names a function without calling it: a constant whose value it stands in depends on it, or else who names it does."""
        place = self.place(named, named)
        for built in self.building:
            self.tr.built[self.m.path, built].append((function, 1.0, place))
        if self.functions or not any(self.tr.constant((self.m.path, built)) for built in self.building):
            self.tr.used.append((place, self.owner(place["call_line"]), function))

    def read(self, node: Any) -> None:
        """A module-level name that code uses, its own module's or an imported one."""
        name, parent = _text(node), node.parent
        if parent.type in _BINDS and parent.child_by_field_name(_BINDS[parent.type]) != node:
            return
        if (local := self.lookup(name)) is not None:
            symbol = local[1] if local[0] == "function" else local[1].node_id if local[0] == "static" else None
            if symbol is not None and self.is_named(node, node, symbol):  # of an inner one only the code around it knows
                self.tr.used.append((self.place(node, node), self.owner(self.written_at(node)[0] + 1), symbol))
            return
        if (name, "") not in self._bound:
            self._bound[name, ""] = self.tr.bind_module_name(self.m, name) or self.store_of(node)
        b, whole = self._bound[name, ""], node
        if b is not None and b[0] == "ns" and parent.type == "member_expression":
            node, whole = parent.child_by_field_name("property"), parent
            member = _text(node)
            if (name, member) not in self._bound:
                self._bound[name, member] = self.tr.resolve_export(b[1], member)
            b = self._bound[name, member]
        if b is None or b[0] != "local":
            return
        used = (b[1].path, b[2])
        symbol = b[1].decls.get(b[2])
        by_name = symbol is not None and (b[2] in b[1].functions or symbol == b[1].component or symbol.endswith(_NAMED_KINDS))
        if symbol is not None and by_name and self.is_named(node, whole, symbol):
            self.hand_on(node, symbol)  # ``fetchChunks(all, assertCoversKeys)``, ``createApp(App)``
        for built in self.building:
            if (self.m.path, built) != used:
                self.tr.built[self.m.path, built].append((used, 1.0, self.place(node, node)))
        if self.functions or not any(self.tr.constant((self.m.path, built)) for built in self.building):
            at = self.written_at(node)
            self.tr.reads[self.owner(at[0] + 1), used].append((self.lines, at))

    def is_named(self, name: Any, whole: Any, symbol: str) -> bool:
        """Whether code names a function, a class or an enum itself, as in ``show(Shop)``, ``[Shop]`` and ``x instanceof Shop``. A call, a base
        of a class and a member that is a symbol, ``Shop.make()``, have a link of their own. *whole*: ``shop.Kind`` for the name ``Kind``."""
        named, around = self.tr.graph.get_node(symbol), whole.parent
        if named is None or _is_called(whole) or around.type in ("extends_clause", "class_heritage"):
            return False
        if named.kind not in (NodeKind.CLASS, NodeKind.ENUM):
            return True
        return (taken := _taken(around)) is None or taken[0] != whole or self._resolved(around)[0] is None

    def visit(self, node: Any, depth: int) -> None:
        t = node.type
        if t == "expression_statement" and self.m.code is not None and node.start_byte in self.m.code.shown:
            self.shows(node, node.named_children[0])
            return
        if t in _READS:
            self.read(node)
            return
        if t in _CLASSES:
            info = None
            local = self.lookup(_text(node.child_by_field_name("name")))
            if t == "class":  # its name is known in it alone
                info = self.tr.class_info(self.m, node)
            elif not self.scopes:
                info = self.m.classes.get(_text(node.child_by_field_name("name")))
            elif local is not None and local[0] == "static":
                info = local[1]
            if info is None:
                info = self.tr.class_info(self.m, node)
            if info is not None:
                self.link_bases(node, info.node_id, info.methods)
            self.classes.append(info)
            if own := self.own_name(node, info):
                self.scopes.append(own)
            for c in node.named_children:
                if (c.named_child_count or c.type in _READS) and c.type not in _NO_CALLS:
                    self.walk(c, depth + 1)
            if own:
                self.scopes.pop()
            self.classes.pop()
            return
        if t in _FUNCTIONS:
            self.function(node, depth)
            return
        if t == "variable_declarator":
            value = node.child_by_field_name("value")
            name = node.child_by_field_name("name")
            if value is not None:
                if not self.scopes and not self.classes and _unwrap(value).type not in _FUNCTIONS:
                    _pattern_names(name, self.building)
                self.walk(value, depth + 1)
                if not self.scopes:
                    self.building = set()
            if name is not None and name.type.endswith("_pattern"):
                self.walk(name, depth + 1)  # its default values may call
            local = self.lookup(_text(name)) if name is not None else None
            if local is not None and local[0] == "function":
                return
            for declared, ty in self.declared(node).items() if self.scopes else ():
                self.bind(declared, ty or _UNKNOWN)
            return
        if t == "for_in_statement":
            right = node.child_by_field_name("right")
            if right is not None:
                self.walk(right, depth + 1)
            if (element := self.element(node)) is not None:
                self.bind(_text(node.child_by_field_name("left")), element)
            left = node.child_by_field_name("left")
            if left is not None and (node.child_by_field_name("kind") is None or left.type.endswith("_pattern")):
                self.walk(left, depth + 1)  # what is given a value, or default values, which may call
            body = node.child_by_field_name("body")
            if body is not None:
                self.walk(body, depth + 1)
            return
        if t in ("member_expression", "subscript_expression"):
            self.used_member(node)
        elif t == "object_pattern":
            self.taken_apart(node)
        elif t == "object":
            self.fields.literal(node)
        if t == "call_expression":
            self.call(node)
        elif t == "new_expression":
            self.new(node)
        elif t in ("jsx_opening_element", "jsx_self_closing_element"):
            self.jsx(node)
        elif t == "assignment_expression":
            self.tr.requests.assigned(self, node)
        for c in node.named_children:
            # Of the leaves (no named children), only a name can matter.
            if (c.named_child_count or c.type in _READS) and c.type not in _NO_CALLS:
                self.walk(c, depth + 1)

    def symbol_of(self, function: Any) -> str | None:
        """The graph node of a function: a declaration, a method, the variable or field that holds it, or the call that gets it."""
        if function.parent is not None and function.parent.type == "arguments":
            return self.m.handed.get((function.start_point.row + 1, function.start_point.column))
        named = function
        while named is not None and named.type in _UNNAMED:
            named = named.parent
        if named is None:
            return None
        if named.parent is not None and named.parent.type == "object":
            return self.m.members.get(_member_at(named))
        name = named.child_by_field_name("name")
        return self.functions_at.get((named.start_point[0] + 1, _text(name))) if name is not None else None

    def function(self, node: Any, depth: int) -> None:
        holder = self.symbol_of(node)
        if holder is not None:
            in_a_symbol = self.holders or self.m.component or any(self.tr.constant((self.m.path, name)) for name in self.building)
            if in_a_symbol and node.parent.type == "arguments":  # ``app.get("/x", (c) => ...)`` in a function: that hands it on
                self.hand_on(node, holder)
            self.holders.append(holder)
        try:
            self._function(node, depth)
        finally:
            if holder is not None:
                self.holders.pop()

    def own_name(self, node: Any, info: ClassInfo | None = None) -> dict[str, Any]:
        """The name that a function or class which is written as a value has inside itself: ``const fold = function f() { f() }``."""
        name = _text(node.child_by_field_name("name")) if node.type in ("function_expression", "class") else ""
        if not name:
            return {}
        if node.type == "class":
            return {name: ("static", info) if info is not None else _UNKNOWN}
        held = self.symbol_of(node)
        return {name: ("function", held, node) if held is not None else _UNKNOWN}

    def parameter_scope(self, node: Any) -> dict[str, Any]:
        """The names a function binds, with the types of its parameters: written, given by the call around it, or expected of it."""
        scope: dict[str, Any] = {}
        expected: list[tuple[Module, Any]] | None = None
        hinted = self.pending.get((node.start_byte, node.end_byte), [])
        for i, p in enumerate(_parameters(node)):
            names: set[str] = set()
            ann = None
            if p.type in ("required_parameter", "optional_parameter"):
                pat = p.child_by_field_name("pattern")
                ann = p.child_by_field_name("type")
                _pattern_names(pat, names)
                simple = pat is not None and pat.type == "identifier"
            else:
                _pattern_names(p, names)
                simple = p.type == "identifier"
            ty = self.tr.ty_from_annotation(self.m, ann) if ann is not None else None
            if ty is None and simple and i < len(hinted):
                ty = hinted[i]
            if ty is None and ann is None and names:
                if expected is None:
                    expected = self.tr.functions_of(self.expected(node))
                ty = _agreed([self.tr.ty_from_annotation(m, _parameter_type(f, i)) if f is not None else None for m, f in expected])
            for n in names:
                scope[n] = ty if (ty and simple) else _UNKNOWN
            pattern = p.child_by_field_name("pattern") if p.type in ("required_parameter", "optional_parameter") else None
            if not simple and pattern is not None:
                self.apart[pattern.id] = ty or (hinted[i] if i < len(hinted) else None)
                scope.update(self.destructured(pattern, ty) if ty else {})
        body = node.child_by_field_name("body")
        for n in _var_names(body) if body is not None and body.type == "statement_block" else ():
            scope.setdefault(n, _UNKNOWN)
        return scope

    def _function(self, node: Any, depth: int) -> None:
        body = node.child_by_field_name("body")
        self.scopes += [self.own_name(node), self.parameter_scope(node)]
        self.functions += 1
        try:
            for p in _parameters(node):  # default values may call
                for c in p.named_children:
                    if c.type != "type_annotation":
                        self.walk(c, depth + 1)
            if body is not None:
                self.walk(body, depth + 1)
        finally:
            self.functions -= 1
            del self.scopes[-2:]

    def destructured(self, pattern: Any, ty: Any) -> dict[str, Any]:
        """``{ a, b: c }`` of a value of type ``ty``: each name's field type (when known)."""
        out: dict[str, Any] = {}
        if pattern is None or pattern.type != "object_pattern":
            return out
        for p in pattern.named_children:
            other = None
            if p.type == "object_assignment_pattern":  # ``{ a = 1 }``
                p, other = p.child_by_field_name("left") or p, p.child_by_field_name("right")
            key, name = p, p
            if p.type == "pair_pattern":
                key, name = p.child_by_field_name("key"), p.child_by_field_name("value")
                if name is not None and name.type == "assignment_pattern":  # ``{ a: b = 1 }``
                    name, other = name.child_by_field_name("left"), name.child_by_field_name("right")
            elif p.type != "shorthand_property_identifier_pattern":
                continue
            if key is None or name is None or name.type not in ("identifier", "shorthand_property_identifier_pattern"):
                continue
            found = self.member_ty(ty, _text(key))
            if found is not None and found[0] == "held" and other is not None and ty[0] != "obj":
                found = _agreed([found, self.infer(other)])  # a declared member may be missing from the value
            if found is not None:
                out[_text(name)] = found
        return out

    # -- what a declaration expects ----------------------------------------------------------------------------------

    def expected(self, node: Any, depth: int = 0) -> list[tuple[Module, Any]]:
        """The types declared for the place an expression is written in, each with the module it is written in: the
        parameter it is passed to, the variable, field or property it is assigned to, or the function it returns from."""
        p = node.parent
        if p is None or depth > 12:
            return []
        t = p.type
        if t in ("as_expression", "satisfies_expression"):
            return [(self.m, p.named_children[-1])]
        if t in ("parenthesized_expression", "non_null_expression", "binary_expression"):
            return self.expected(p, depth + 1)
        if t == "ternary_expression":
            return self.expected(p, depth + 1) if p.child_by_field_name("condition") != node else []
        if t in ("variable_declarator", "public_field_definition"):
            ann = p.child_by_field_name("type")
            return [(self.m, ann)] if ann is not None else []
        if t == "arguments":
            args = _arguments(p.parent)
            index = args.index(node)
            if any(a.type == "spread_element" for a in args[:index]):
                return []  # it may stand for any number of arguments
            functions = [(m, f) for m, f in self.callee_functions(p.parent) if _accepts(self.tr, m, f, args)]
            types = [(m, _parameter_type(f, index) if f is not None else None) for m, f in functions]
            given = p.parent.child_by_field_name("type_arguments") is not None
            return [(m, None if given and _names_own_parameter(ann) else ann) for m, ann in types]
        if t == "return_statement" or (t == "arrow_function" and p.child_by_field_name("body") == node):
            while p is not None and p.type not in _FUNCTIONS:
                p = p.parent
            return self.expected_return(p, depth) if p is not None else []
        if t == "pair" or (node.type == "method_definition" and t == "object"):
            holder, key = (p.parent, p.child_by_field_name("key")) if t == "pair" else (p, node.child_by_field_name("name"))
            out = []
            for m, ann in self.expected(holder, depth + 1):
                ty = self.tr.ty_from_annotation(m, ann)
                member_name = _text(key).strip("'\"")
                for c in self.tr._chain(ty[1], member_name) if ty and ty[0] == "class" else ():
                    member = c.typed.get(member_name)
                    if member is not None:
                        out.append((c.module, member if member.type in _METHOD_SIGNATURES else member.child_by_field_name("type")))
                        break
            return out
        return []

    def expected_return(self, function: Any, depth: int) -> list[tuple[Module, Any]]:
        is_async = any(c.type == "async" for c in function.children)
        ret = function.child_by_field_name("return_type")
        found = (
            [(self.m, ret)]
            if ret is not None
            else [
                (m, r)
                for m, f in self.tr.functions_of(self.expected(function, depth + 1))
                for r in [f.child_by_field_name("return_type") if f is not None else None]
            ]
        )
        return [(m, self.tr.promised(m, r) if is_async and r is not None else r) for m, r in found]

    def callee(self, call: Any) -> Any:
        return _called(call) if self.m.prefixed else call.child_by_field_name("function")

    def callee_functions(self, call: Any) -> list[tuple[Module, Any]]:
        """The declarations of what a call or ``new`` calls: overloads when there are any, else the function itself."""
        if call.type == "new_expression":
            c = self.class_value(_unwrap(call.child_by_field_name("constructor")))
            return _overloads(c.module, c.functions.get("constructor", [])) if c is not None else []
        return self.functions_behind(_unwrap(self.callee(call)))

    def functions_behind(self, fn: Any) -> list[tuple[Module, Any]]:
        """The declarations of the function that an expression stands for: the callee of a call, or the name of a tag."""
        if fn is None:
            return []
        if fn.type == "identifier":
            local = self.here(fn)
            if local is not None:
                return [(self.m, local[2])] if local[0] == "function" else []
            return self.tr.functions_named(self.tr.bind_module_name(self.m, _text(fn)))
        if fn.type != "member_expression":
            return []
        ot, prop = self.infer(fn.child_by_field_name("object")), _text(fn.child_by_field_name("property"))
        if ot and ot[0] == "ns":
            return self.tr.functions_named(self.tr.resolve_export(ot[1], prop))
        for c in self.tr._chain(ot[1], prop) if ot and ot[0] in ("class", "static") else ():
            if prop in c.functions:
                return _overloads(c.module, c.functions[prop])
            if c.fields.get(prop, ("", None))[0] == "ann":  # also a getter
                return self.tr.functions_of([(c.module, c.fields[prop][1])])
            if prop in c.typed:
                return self.tr.functions_of([(c.module, c.typed[prop])])
        return []

    # -- inference -------------------------------------------------------------------------------------------------

    def cls(self) -> ClassInfo | None:
        return self.classes[-1] if self.classes else None

    def infer(self, expr: Any, depth: int = 0) -> Any:
        ty = self.infer_operand(expr, depth)
        if self.m.prefixed and expr is not None:
            only_awaits = self.m.prefixed.get((expr.start_byte, expr.end_byte, expr.type))
            if only_awaits is not None:
                return ty[1] if only_awaits and ty and ty[0] == "promise" else None
        return self.as_checked(expr, ty) if self.m.checks and expr is not None and expr.type in _CHECKED else ty

    def as_checked(self, expr: Any, ty: Any) -> Any:
        """The type of a value after what the code has asked of it by then: ``if (c instanceof Box) c.open()``."""
        path = path_of(expr)
        checks = self.tr.checks(self.m).get(path, ()) if path is not None else ()
        if path is None or not checks:
            return ty
        places = self.m.assigned.get(path[0], []) + [at for at, member, _ in self.m.written.get(path[0], ()) if member in (None, *path[1:2])]

        def written(start: int, end: int) -> bool:
            return any(start <= at < end and not self.is_given(at, expr) for at in places)

        def changes(place: Any) -> bool:
            """Whether a name can be given anew after a place: behind it, in a loop around it, or by another function whenever it runs."""
            root, function = self.m.tree.root_node, _function_around(place)
            for at in places:
                node = root.descendant_for_byte_range(at, at + 1)
                if at >= place.start_byte or _function_around(node).id != function.id:
                    return True
                while node is not None and not (node.start_byte <= place.start_byte and place.end_byte <= node.end_byte):
                    node = node.parent
                while node is not None and node.id != function.id:
                    if node.type in REPEATS:
                        return True
                    node = node.parent
            return False

        use = Use(expr, written, changes, lambda node: path[0] in self.tr.bound_in(self.m, node))
        said: set[tuple[bool, str]] = set()  # the same check again says nothing new
        for check in checks:
            if (check.holds, _text(check.cls)) not in said and use.sees(check):
                said.add((check.holds, _text(check.cls)))
                cls = self.class_value(check.cls)
                if cls is not None:
                    options = [] if ty is None else ty[1] if ty[0] == "one of" else [ty]
                    kept = [o for o in options if check.holds == (o[0] == "class" and self.tr.is_one(o[1], cls))]
                    if not kept and check.holds:  # of a written type that is not read, one that is built on it may be meant
                        kept = [("class", cls), *([] if ty is not None or self.says_nothing(expr) else [_UNKNOWN])]
                    ty = _agreed(kept) if kept else ty
        return ty

    def says_nothing(self, expr: Any) -> bool:
        """Whether no type is written for a name or a member, or one that is nothing but ``any`` or ``unknown``."""
        return _text(self.written_type(_unwrap(expr))).removeprefix(":").strip() in ("", "any", "unknown")

    def written_type(self, expr: Any) -> Any:
        """The annotation of a variable, a parameter or a field."""
        if expr.type in _READS:
            name, scope = _text(expr), self.tr.scope_of(self.m, expr)
            if scope is None:
                return self.m.variables.get(name, (None, None))[0]
            return next((d.child_by_field_name("type") for d in self.tr.variable(self.m, name, scope).declarations if _names_one(d)), None)
        taken = _taken(expr)
        holder = self.infer(taken[0]) if taken is not None and taken[0] is not None else None
        if taken is None or holder is None or holder[0] != "class":
            return None
        fields = (c.fields.get(taken[1], ("", None)) for c in self.tr._chain(holder[1], taken[1]))
        return next((node for how, node in fields if how == "ann"), None)

    def is_given(self, at: int, expr: Any) -> bool:
        """Whether an expression is part of the value that is written at a place: ``item = item.next()`` reads the one before."""
        node = self.m.tree.root_node.descendant_for_byte_range(at, at + 1)
        while node is not None and node.type != "assignment_expression":
            node = node.parent
        return node is not None and node.child_by_field_name("left").end_byte <= expr.start_byte < node.end_byte

    def infer_operand(self, expr: Any, depth: int) -> Any:
        """The type of an expression without an operator that the grammar puts inside it."""
        if expr is None or depth > 12:
            return None
        t = expr.type
        if t in ("as_expression", "type_assertion"):
            value, cast = _cast(expr)
            return self.infer(value, depth + 1) if cast is None else self.tr.ty_from_annotation(self.m, cast)
        if t == "satisfies_expression":  # checks the value against a type and leaves its own
            return self.infer(next(iter(expr.named_children), None), depth + 1)
        if t in ("non_null_expression", "parenthesized_expression"):
            return self.infer(next(iter(expr.named_children), None), depth + 1)
        if t == "await_expression":
            ty = self.infer(next(iter(expr.named_children), None), depth + 1)
            options = ty[1] if ty and ty[0] == "one of" else [ty]
            return _agreed([o[1] if o and o[0] == "promise" else None if o and o[0] == "package" else o for o in options])
        if t == "this":
            return self.this_ty(expr)
        if t in _READS:
            local = self.here(expr)
            if local is not None:
                return None if local is _UNKNOWN else local
            if (store := self.store_of(expr)) is not None:
                return of_store(self.tr.value_ty(store))
            ty = self.of_file(expr)
            if self.in_markup(expr):
                is_given = ty is None and self.tr.bind_module_name(self.m, _text(expr)) is None  # no name of the script: a property
                return self.member_ty(self.tr.given_to(self.m), _text(expr)) if is_given else opened(ty)
            return self.tr.after_writes(self.m, self.m.tree.root_node, _text(expr), ty)  # this file may put another function there
        if t == "new_expression":
            ctor = expr.child_by_field_name("constructor")
            name = _text(ctor)
            if name in builtin.MAPS | builtin.ITERABLES and self.lookup(name) is None and self.tr.is_builtin(self.m, ctor):
                targs = expr.child_by_field_name("type_arguments")
                args = list(targs.named_children) if targs is not None else []
                if args:
                    inner = self.tr.ty_from_annotation(self.m, args[-1])
                    return (("map" if name in builtin.MAPS else "elem"), inner) if inner else None
                return None
            c = self.class_value(ctor)
            if c is None:
                made = self.infer(ctor, depth + 1)
                return ("package", made[1], f"new {made[2]}()") if made and made[0] == "package" else None
            return ("class", c)
        if t == "member_expression":
            obj, prop = expr.child_by_field_name("object"), _text(expr.child_by_field_name("property"))
            ot = self.infer(obj, depth + 1)
            return self.member_ty(ot, prop)
        if t == "object":
            return ("obj", (self.m.path, expr.start_byte), self.tr.object_members(self.m, expr, lambda v: self.infer(v, depth + 1)))
        if t == "subscript_expression":
            ot = self.infer(expr.child_by_field_name("object"), depth + 1)
            return ot[1] if ot and ot[0] in ("elem", "map") else None
        if t == "call_expression":
            return self.call_result(expr, depth)
        if t == "binary_expression":
            op = next((c for c in expr.children if not c.is_named), None)
            if op is not None and op.type in ("??", "||"):
                return self.either(expr.child_by_field_name("left"), expr.child_by_field_name("right"), depth)
            return None
        if t == "ternary_expression":
            return self.either(expr.child_by_field_name("consequence"), expr.child_by_field_name("alternative"), depth)
        return None

    def member_ty(self, ot: Any, prop: str) -> Any:
        """The type of a member of a value of this type; ``("held", function)`` for a member that is a function."""
        if ot is None:
            return None
        if ot[0] == "one of":
            return _agreed([self.member_ty(o, prop) for o in ot[1]])
        if ot[0] == "ns":
            return self.tr.value_ty(self.tr.resolve_export(ot[1], prop))
        if ot[0] == "package":
            return _then(ot, prop)
        if ot[0] == "obj" and isinstance(ot[2].get(prop), tuple):
            return ot[2][prop]
        if ot[0] == "class" and (declared := self.tr.field_ty(ot[1], prop)) is not None:
            return declared
        held = self.member(ot, prop)[0] if ot[0] in ("class", "static", "obj") else None
        return ("held", held) if held is not None else None

    def given_this(self, function: Any) -> Any:
        """What stands for ``this`` in a function expression, where the code around it says so: ``X`` in ``function () {}.bind(X)``,
        ``.call(X)`` and ``.apply(X)``, and in ``list.map(function () {}, X)``."""
        whole, around = function, function.parent
        while around is not None and around.type == "parenthesized_expression":
            whole, around = around, around.parent
        if around is not None and around.type == "member_expression" and _text(around.child_by_field_name("property")) in _GIVE_THIS:
            call = around.parent
            named = call is not None and call.type == "call_expression" and self.callee(call) == around
            return next(iter(_arguments(call)), None) if named else None
        call = around.parent if around is not None and around.type == "arguments" else None
        if call is None or call.type != "call_expression" or len(args := _arguments(call)) < 2 or args[0] != whole:
            return None
        fn = self.callee(call)
        if fn is None or fn.type != "member_expression" or _text(fn.child_by_field_name("property")) not in builtin.ARRAY_CALLBACKS:
            return None
        on = self.infer(fn.child_by_field_name("object"))
        return args[1] if on is None or on[0] not in ("class", "static", "obj", "ns") else None

    def said_of(self, literal: Any) -> list[Any]:
        """The types that are written for the place an object literal stands in, None for one that cannot be read."""
        return [self.tr.ty_from_annotation(m, ann) for m, ann in self.expected(literal)]

    def said_of_this(self, this: Any) -> list[Any]:
        """The same for ``this`` in a method of such a literal."""
        literal = _whose_this(this)[1]
        return self.said_of(literal) if literal is not None else []

    def this_ty(self, this: Any) -> Any:
        """The type of ``this``: the object literal whose method it stands in, or the class."""
        function, obj = _whose_this(this)
        if obj is None:
            if function.type in ("function_declaration", "function_expression", "generator_function", "generator_function_declaration"):
                given = self.given_this(function)  # what calls it decides
                return self.infer(given) if given is not None else None
            c = self.cls()
            return ("class", c) if c is not None else None
        ty = ("obj", (self.m.path, obj.start_byte), self.tr.object_members(self.m, obj))
        ty = self.tr.after_writes(self.m, obj, "this", ty)
        holder = obj.parent
        if holder is None or holder.type != "variable_declarator":
            return ty
        if holder.child_by_field_name("type") is not None:
            return None
        return self.tr.after_writes(self.m, _function_around(holder), _text(holder.child_by_field_name("name")), ty)

    def either(self, a: Any, b: Any, depth: int) -> Any:
        """The type of a value that is one of two expressions: the one both have, where ``null`` has none."""
        values = [_unwrap(e) for e in (a, b)]
        return _agreed([self.infer(e, depth + 1) for e in values if not self.tr.is_nothing(self.m, e)])

    def call_result(self, call: Any, depth: int) -> Any:
        fn = self.callee(call)
        if fn is None:
            return None
        args = _arguments(call)
        if fn.type == "import":
            specifier = _fixed_text(args[0]) if args else None
            if specifier is None:
                return None
            module = self.tr.target(self.m, specifier, "import")
            loaded = ("ns", module) if module is not None else self.tr.of_package(self.m, specifier, "*")
            return ("promise", loaded) if loaded is not None else None
        if (ty := kept(self, call, fn, args)) is not None:
            return ty
        if fn.type == "identifier":
            local = self.here(fn)
            if local is not None:
                if local[0] == "package":
                    return _then(local, "()")
                return self.tr.ty_from_annotation(self.m, local[2].child_by_field_name("return_type")) if local[0] == "function" else None
            return self.tr.return_ty(self.tr.bind_module_name(self.m, _text(fn)), args)
        if fn.type == "member_expression":
            obj, prop = fn.child_by_field_name("object"), _text(fn.child_by_field_name("property"))
            ot = self.infer(obj, depth + 1)
            if ot is None:
                return None
            if ot[0] in ("class", "static"):
                return self.tr.method_return(ot[1], prop, args)
            if ot[0] == "ns":
                return self.tr.return_ty(self.tr.resolve_export(ot[1], prop), args)
            if ot[0] == "package":
                return _then(_then(ot, prop), "()")
            if ot[0] == "elem":
                return ot[1] if prop in builtin.ARRAY_ELEMENT else ot if prop in builtin.ARRAY_SAME or prop == "values" else None
            if ot[0] == "map":
                return (
                    ot[1]
                    if prop in builtin.MAP_VALUE
                    else ot
                    if prop in builtin.MAP_SAME
                    else ("elem", ot[1])
                    if prop == "values"
                    else None
                )
        return None

    def class_value(self, ref: Any) -> ClassInfo | None:
        """The class a value expression (`C`, `ns.C`) names, honouring local shadowing."""
        if ref is None:
            return None
        if ref.type == "identifier":
            local = self.here(ref)
            if local is not None:
                return local[1] if local[0] == "static" else None
            c = self.tr.class_named(self.m, ref)
            if c is not None and c.node_id is not None:
                self.node_of(self.tr.bind_module_name(self.m, _text(ref)))  # notes a second name
            return c
        if ref.type == "member_expression":
            ot = self.infer(ref.child_by_field_name("object"))
            if ot and ot[0] == "ns":
                b = self.tr.resolve_export(ot[1], _text(ref.child_by_field_name("property")))
                if b and b[0] == "local":
                    return b[1].classes.get(b[2])
        return None

    # -- sites -----------------------------------------------------------------------------------------------------

    def _resolved(self, fn: Any) -> tuple[str | None, str]:
        """Graph node and tier a callee expression names: a function, constant or class at module level."""
        self.names = []
        if fn.type == "identifier":
            local = self.here(fn)
            if local is not None:
                if local[0] == "function":
                    return local[1], "same_file"
                if local[0] == "static":
                    return local[1].node_id, "same_file"
                if local[0] == "held":
                    return local[1], "receiver_method"
                self.tr.stats["skip:local"] += 1
                return None, ""
            bound = self.tr.bind_module_name(self.m, _text(fn))
            node, tier = self.node_of(bound)
            symbol = self.tr.graph.get_node(node) if node is not None else None
            if symbol is None or symbol.kind == NodeKind.CONSTANT:
                ty = self.tr.value_ty(bound)
                if ty is not None and ty[0] == "held":  # ``const f = book.seal``: a second name of that function
                    self.names.append(node)
                    return ty[1], "receiver_method"
            return node, tier
        if fn.type == "member_expression":
            obj, prop = fn.child_by_field_name("object"), _text(fn.child_by_field_name("property"))
            if obj is not None and obj.type == "super":
                base = self.tr.base_of(self.cls()) if self.cls() else None
                r = self.tr.method_of(base, prop) if base else None
                return (r[1], "receiver_method") if r else (None, "")
            return self.member(self.infer(obj), prop)
        return None, ""

    def origin(self, call: Node) -> tuple[str, str] | None:
        """Where what a call or ``new`` calls comes from when it is none of the repository: ("axios", "create().get") for a
        package, by the specifier of its import and the way to the function, or ("", "fetch") for a global that nothing
        shadows. The way starts at the export: ``default.get``, or ``get`` through ``* as`` and ``require``."""
        fn = _unwrap(call.child_by_field_name("constructor") or self.callee(call))
        if fn is None:
            return None
        value = self.infer(fn)
        if value is not None:
            return (value[1], value[2]) if value[0] == "package" else None
        first, way = fn, []
        while first is not None and first.type == "member_expression":
            way.insert(0, _text(first.child_by_field_name("property")))
            first = _unwrap(first.child_by_field_name("object"))
        if first is None or first.type != "identifier" or self.lookup(_text(first)) is not None or not self.tr.is_builtin(self.m, first):
            return None
        return "", ".".join(way if way and _text(first) == "globalThis" else [_text(first), *way])

    def member(self, ot: Any, prop: str) -> tuple[str | None, str]:
        """Graph node and tier of a member of a value of this type."""
        if ot is None:
            return None, ""
        if ot[0] == "one of":  # one method for all of them, as when a subclass does not replace it
            found = {self.member(o, prop) for o in ot[1]}
            return found.pop() if len(found) == 1 else (None, "")
        if ot[0] == "class":
            r = self.tr.method_of(ot[1], prop)
            return (self.tr.of_that_name(r[1], static=False), "receiver_method") if r else (None, "")
        if ot[0] == "static":
            r = self.tr.method_of(ot[1], prop)
            return (self.tr.of_that_name(r[1], static=True), self._tier(ot[1].module)) if r else (None, "")
        if ot[0] == "ns":
            return self.node_of(self.tr.resolve_export(ot[1], prop))
        if ot[0] == "obj" and isinstance(ot[2].get(prop), str):
            return ot[2][prop], "receiver_method"
        return None, ""

    def call(self, node: Any) -> None:
        self.names = []
        fn = self.callee(node)
        if fn is None:
            return
        fn = _unwrap(fn)
        if fn.type == "super":
            c = self.cls()
            base = self.tr.base_of(c) if c is not None else None
            if base is not None:
                self.edge(node, fn, base.node_id, self._tier(base.module), "super")
            return
        if fn.type == "member_expression":
            prop = _text(fn.child_by_field_name("property"))
            obj = fn.child_by_field_name("object")
            if prop in ("call", "apply") and obj is not None:
                target, tier = self._resolved(_unwrap(obj))
                if target is not None and self.kinds.get(target, NodeKind.FUNCTION) != NodeKind.CLASS:
                    self.edge(node, obj, target, tier, "call")
                    return
            ot = self.infer(obj)
            if ot and prop in {"elem": builtin.ARRAY_CALLBACKS, "map": builtin.MAP_CALLBACKS}.get(ot[0], ()):
                args = node.child_by_field_name("arguments")
                for a in args.named_children if args is not None else ():
                    if a.type in _FUNCTIONS:
                        self.pending[(a.start_byte, a.end_byte)] = [ot[1]]
                        break
        target, tier = self._resolved(fn)
        if target is not None:
            hook = fn.type == "identifier" and is_hook_name(_text(fn)) and self.kinds.get(self.owner(self.line_of(node))) in _REACT
            self.edge(node, fn, target, tier, "call", EdgeType.USES_HOOK if hook else EdgeType.CALLS)
            self.tr.given.inside(self, node, target)
            if target in self.tr.constants:  # a constant may hold a client of a package: ``const api = ofetch.create()``
                self.tr.requests.call(self, node, _arguments(node))
            return
        self.tr.stats["unresolved"] += 1
        if (taken := _taken(fn)) is not None:  # ``this.onSave()`` runs what the field holds
            self.fields.member(fn, *taken)
        arguments = _arguments(node)
        self.tr.requests.call(self, node, arguments)
        self.tr.loads.call(self, node, arguments)
        self.tr.given.outside(self, node, arguments)
        found: list[str | None] = []
        if fn.type == "identifier" and (held := self.here(fn)) is not None and held[0] == "one of":
            found = [option[1] if option[0] == "held" else None for option in held[1]]
        elif fn.type == "member_expression" and ot and ot[0] == "one of":
            found = [self.member(option, prop)[0] for option in ot[1]]
        elif fn.type == "member_expression" and ot and ot[0] == "class":
            found += self.tr.choices(ot[1], prop)
        self.may_run(node, fn, found)

    def may_run(self, site: Any, named: Any, found: list[str | None]) -> None:
        """Notes what a call may run: one of several, or something that is not known. *named*: what is called, as it is written."""
        targets = [target for target in dict.fromkeys(found) if target is not None]
        if targets:
            place = self.place(site, named)
            for target in targets:
                self.possible.append((place, self.owner(place["call_line"]), target))
                for built in self.building:
                    self.tr.built[self.m.path, built].append((target, 0.5, place))

    def new(self, node: Any) -> None:
        self.names = []
        made = _unwrap(node.child_by_field_name("constructor"))
        c = self.class_value(made)
        if c is not None and c.node_id is not None:
            self.edge(node, made, c.node_id, self._tier(c.module), "new")
            self.fields.made(node, c, _arguments(node))
        elif c is None:
            self.tr.requests.new(self, node, _arguments(node))
            self.tr.given.outside(self, node, _arguments(node))
            target, tier = self._resolved(made) if made is not None else (None, "")
            component = self.tr.graph.get_node(target) if target is not None else None
            if component is not None and component.kind == NodeKind.COMPONENT:
                self.edge(node, made, target, tier, "new")  # ``new App({ target })``, as a Svelte app is started

    def link_possible(self) -> None:
        """One uncertain link to each method a call may run."""
        for place, caller, target in self.possible:
            if caller != target:
                self.tr.called[caller, target] += places_of(place)
                metadata = {"resolution_tier": "receiver_method", **place, "call_kind": "possible", "language": "typescript"}
                self.edges.append(Edge(source_id=caller, target_id=target, type=EdgeType.CALLS, confidence=0.5, metadata=metadata))

    def own_classes(self) -> list[GraphNode]:
        return [n for n in self.tr.nodes_by_file.get(self.m.path, ()) if n.kind == NodeKind.CLASS]

    def jsx(self, node: Any) -> None:
        name = node.child_by_field_name("name")
        if name is not None and (name.type != "identifier" or _text(name)[:1].isupper()):
            types = (self.tr.ty_from_annotation(m, _parameter_type(f, 0)) for m, f in self.functions_behind(name) if f is not None)
            self.fields.properties(node, list(types))
            self.shows(node, name)

    def shows(self, node: Any, name: Any) -> None:
        """The markup shows a component, by the name that the code has for it."""
        target, tier = self._resolved(name) if name.type in ("identifier", "member_expression") else (None, "")
        if target is not None:
            self.edge(node, name, target, tier, "jsx", EdgeType.RENDERS)


def trace_ts_calls(graph: KnowledgeGraph, frontend_root: Path, changed_files: set[str] | None = None) -> dict:
    """Add CALLS / RENDERS / USES_HOOK edges for call sites inside TS/JS files (all files, or only ``changed_files``)."""
    if not frontend_root or not Path(frontend_root).exists():
        return {}
    from pipeline.languages.ts_public_api import mark_public_api  # it reads this module's tables
    from pipeline.ts_parser import PARSED

    tracer = TsCallTracer(graph, Path(frontend_root))
    try:
        added = tracer.run(changed_files)
        mark_public_api(tracer)
    finally:
        PARSED.clear()  # trees are only shared within one build
        from pipeline import ts_import_resolver as tsr

        tsr.LOADED.clear()
    logger.info("TS call tracer: %d edges (%s)", added, dict(tracer.stats.most_common(12)))
    return {"edges": added, **tracer.stats}
