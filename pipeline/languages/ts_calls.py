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
import re
import sys
import weakref
from bisect import bisect_left
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Container, Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import cache, cached_property, lru_cache, partial
from heapq import merge
from itertools import chain, zip_longest
from operator import itemgetter
from pathlib import Path
from typing import Any, Literal, NamedTuple, NotRequired, TypedDict, TypeVar, overload

from tree_sitter import Node

from code_intel.constants import (
    ASKED_OF_SETTINGS,
    BASE_ASKED,
    BASES_GIVEN,
    BUILT,
    GIVEN,
    INSTALLED_FUNCTION_BODY,
    LOADS,
    MAY_RUN,
    MEMBER_DEPENDENCY,
    MEMBER_INSTALLATIONS,
    EdgeType,
    NodeKind,
)
from code_intel.graph import KnowledgeGraph, Place, each_call, in_order, nth_base, places_of
from code_intel.models import Edge
from code_intel.models import Node as GraphNode
from pipeline.api_client_mapper import ASKED_ANEW, OF_REQUESTS, place_requests, put_notes, put_requests
from pipeline.frameworks.tsast import walk as walk_syntax
from pipeline.languages import ts_builtins as builtin
from pipeline.languages.ts_dispatch import TAKES_PLACE, link_dispatch, link_given_bases
from pipeline.languages.ts_field_uses import MORE, OWN, FieldUses, set_anew
from pipeline.languages.ts_given import Given
from pipeline.languages.ts_kept import given_to, is_svelte, kept, of_store, opened
from pipeline.languages.ts_loads import Loads
from pipeline.languages.ts_requests import Requests
from pipeline.languages.ts_sends import Sends
from pipeline.overrides import OUTSIDE_BASES
from pipeline.parse_cache import typescript_files
from pipeline.repo_files import RepositoryFiles
from pipeline.source import read_source
from pipeline.ts_checks import REPEATS, Check, Use, checks_of, path_of
from pipeline.ts_components import Code
from pipeline.ts_fields import (
    CALLABLE_VALUE,
    EXTERNAL_LITERAL_KEYS,
    alias_of,
    description_owner,
    external_literal_symbols,
    is_external_literal,
)
from pipeline.ts_file_walker import is_ts
from pipeline.ts_files import note_prefix, ts_mount
from pipeline.ts_flow import Flow, Held, Marks
from pipeline.ts_modules import below
from pipeline.ts_parser import (
    ASSIGNED_FUNCTION_AT,
    LATE_VALUE_EXPORT,
    MUTABLE_FUNCTION_AT,
    MUTABLE_FUNCTION_PARAMETERS,
    NO_COMMONJS_RECEIVER,
    CommonJS,
    _installation_scope,
    _member_path,
    assignment_spine,
    commonjs_exports,
    commonjs_receiver_source,
    handed_back,
    is_hook_name,
    member_body,
    names_from_react,
    require_alias,
)
from pipeline.ts_parser import unwrap_expression as _unwrap
from pipeline.ts_recover import POSTFIX, calling, marked, modules_in_types, prefixed
from pipeline.ts_recover import called as _called
from pipeline.ts_scopes import CLASSES as _CLASSES
from pipeline.ts_scopes import DECLARATIONS as _DECLARATIONS
from pipeline.ts_scopes import FUNCTIONS as _FUNCTIONS
from pipeline.ts_scopes import NO_CALLS as _NO_CALLS
from pipeline.ts_scopes import Extent, array_binding_value, block_function_binding, extent, member_key, names_bound_by, node_at
from pipeline.ts_scopes import block_names as _block_names
from pipeline.ts_scopes import parameters as _all_parameters
from pipeline.ts_scopes import pattern_names as _pattern_names
from pipeline.ts_scopes import var_names as _var_names
from pipeline.ts_shown import returned_by, shows_its_body

logger = logging.getLogger(__name__)

_NamespaceUse = TypeVar("_NamespaceUse")
_InCall = Callable[["Module", Any, Any, dict[str, Any]], Any]  # the type of an annotation of a signature, in one call of it, and what stands for
# the type parameters around it
_TAKES_IT = ("takes it",)  # what ``(x: Shop) => ...`` says of T where ``(x: T) => void`` is asked for

_REACT = frozenset({NodeKind.COMPONENT, NodeKind.HOOK})  # what may call a hook, by React's rules
_BASES = {"extends_clause": EdgeType.EXTENDS, "extends_type_clause": EdgeType.EXTENDS, "implements_clause": EdgeType.IMPLEMENTS}
_NAMES = frozenset({"identifier", "type_identifier", "member_expression", "nested_type_identifier"})
_GIVES_A_CLASS = frozenset({"call_expression", "identifier", "member_expression", "parenthesized_expression", "class"})  # behind ``extends``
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
_HANDS_ON = frozenset(  # what an object literal can stand in, between it and the call that gets it
    {"pair", "object", "array", "parenthesized_expression", "arguments", "ternary_expression", "binary_expression", "non_null_expression"}
    | {"as_expression", "satisfies_expression"}
)
_TYPE_NAMES = frozenset({"type_identifier", "nested_type_identifier"})
_WRITTEN_KEYS = frozenset({"pair", "shorthand_property_identifier", "method_definition"})
_ASSIGNS = frozenset({"assignment_expression", "augmented_assignment_expression"})
# What a pattern stands in that says what is taken apart.
_HANDS_OVER = frozenset(
    {"variable_declarator", "assignment_expression", "assignment_pattern", "for_in_statement", "required_parameter", "optional_parameter"}
)
_BLOCKS = frozenset({"statement_block", "switch_body", "for_statement", "for_in_statement", "catch_clause"})
_CLASS_FIELDS = frozenset({"public_field_definition", "property_definition", "field_definition"})
_METHOD_SIGNATURES = frozenset({"abstract_method_signature", "method_signature"})
_MEMBERS_WITHOUT_FUNCTION_SCOPE = _CLASS_FIELDS | _METHOD_SIGNATURES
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
_SEES_A_LIST = frozenset({"member_expression", "subscript_expression", "for_in_statement", "return_statement", "arrow_function"})
# Around a value that is the very same one, and around one that is only looked at there.
_SAME_VALUE = frozenset({"parenthesized_expression", "as_expression", "satisfies_expression", "non_null_expression", "await_expression"})
_LOOKS_AT = frozenset(
    {"do_statement", "expression_statement", "for_in_statement", "for_statement", "if_statement", "spread_element", "subscript_expression",
     "switch_statement", "unary_expression", "while_statement"}
)  # fmt: skip
_GIVE_THIS = frozenset({"apply", "bind", "call"})  # Function's methods that say what ``this`` is
_NO_VALUE = frozenset({"never", "null", "undefined", "void"})  # as a part of a union, a type without members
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
_ANYTHING = ("unknown", "anything")  # ``unknown | A`` is ``unknown``: that it can be an A says nothing
_LEFT_OUT = ("unknown", "left out")  # of a type that says that a member is not there, ``Omit<Till, "price">``
_NAMES_ASKED = ("unknown", "names")  # and which, for K of ``Omit<T, K>``: those of ``"size" | "id"``, and those that only a condition gives
_FAR = ("unknown", "far")  # a type of the language or of a package: a class of the project can be built on it, ``extends Error``
_NO_CLASS = ("unknown", "no class")  # and here nothing is lost: a text or a function is no instance of a class
_OF_A_TYPE = frozenset({"class", "elem", "map", "promise", "tuple"})  # all values of it have these members; the others stand for one thing
_FURTHER = "...()"  # the way to a value of a package that a variable has got from itself, ``wait = wait.info()``: somewhere further on
_NOTHING: tuple[Any, ...] = ("nothing",)  # of a variable before it is set, and of a value that only comes from itself: ``x = x.next``
_ABSENT_MEMBER = ("absent member",)  # A property read gives undefined, so destructuring uses its initializer.
_UNASKED = ("unasked",)  # None already answers the question of a required export for this call.
_METHOD_SIGNATURES = frozenset({"method_signature", "abstract_method_signature"})
_CALLED = _FUNCTIONS | _METHOD_SIGNATURES | {"call_signature", "function_signature", "function_type"}  # each call says what their T is
_TYPE_DECLARATIONS = _CLASSES | {"interface_declaration", "type_alias_declaration", "enum_declaration"}
_LITERAL_TYPES = {"string": "string", "template_string": "string", "number": "number", "true": "boolean", "false": "boolean"}
_SAME_OR_AWAITED = ("satisfies_expression", "non_null_expression", "parenthesized_expression", "await_expression")
_MAX_CHAIN = 12
_COPIES = builtin.SAME_MEMBERS - {"NonNullable"}  # they make a type anew
_MAX_KEPT = 50_000  # answers about a place in the code that are kept while a graph is made
_MAX_AGAIN = 3  # how often a type that holds itself, ``type Tree = Leaf | Tree[]``, is opened
_MAX_ROUNDS = 6  # how often the types of values that need one another are found again
_MAX_OPEN = 60  # values that need one another, one inside the other
_MAX_HELD = 6  # and how many names of types, each for a list, map or promise of the next one
_MAX_ASKED = 60  # types that need one another, one inside the other
_MAX_FRAMES = 100 * _MAX_ASKED  # calls of Python that these take, one inside the other: 14 to 30 each were counted, and Python ends at 1,000
_MAX_INSIDE_ITSELF = 20  # how often one ``Omit`` or ``Pick`` of an alias stands inside itself, ``Rest<Rest<Till>>``
_MAX_PARTS_READ = 1000  # how many ``Omit`` and ``Pick`` are looked into for the ends of one type
_MAX_CONDITIONS = 8  # one inside the other, that say which names a type has: each asks both of its ends
_MAX_USES = 64  # how often one alias is read for itself in a type, with what is written for its parameters there


def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


def _parts(name: Any) -> list[str]:
    """``all``, ``Shop`` of ``all.Shop``, which can go over several lines and have a comment inside."""
    if "/" in (text := _text(name)) and name.type in ("member_expression", "nested_identifier", "nested_type_identifier"):
        return [part for c in name.named_children if c.type != "comment" for part in _parts(c)]
    return [part.strip() for part in text.split(".")]


class _Place(TypedDict):
    """Where a call or use stands. ``call_at``: its name, line from 1 and column from 0 in characters; not there where none is written."""

    call_line: int
    call_at: NotRequired[list[int]]
    installed_function_body: NotRequired[bool]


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
    heritage: Any = None  # of a class: the `extends` value expression
    above: ClassInfo | None = None  # what it extends where a function was given that: ``(Base) => class extends Base {}``
    shape: bool = False  # an interface / object type: fields only
    described: bool = False  # the field names came from the description passed to a package
    external_literal: bool = False  # plain arguments used only as possible sources of result fields
    parts: list[Node] = field(default_factory=list)  # the types that an interface extends, or an ``A & B`` is made of
    entries: Any = None  # the type of each member without a name of its own: ``[key: string]: T``, ``[K in Names]: T``
    joined: bool = False  # ``A & B``: a member can come from any part, not from the first that has it
    body: Any = None  # a class's
    declaration: Any = None  # of a class or an interface: where its type parameters are written
    itself: ClassInfo | None = None  # a class's: what it has itself and none of its objects, its static members
    whose: ClassInfo | None = None  # of such an ``itself``: the class
    stands: dict[str, tuple[Any, Any]] = field(default_factory=dict)  # of ``{ value: T }`` in a call: T, and its type there
    depth: int = 0  # how many such types stand in one another
    ways: dict[tuple[str, bool], Any] = field(default_factory=dict)  # see `_ways`
    declared: dict[tuple[str, bool], str | None] = field(default_factory=dict)  # see `FieldUses._declared`

    def declares(self, name: str) -> bool:
        """Whether it has a member itself. The one without a name, "", is what an index signature gives all the others: ``[id: string]: Dog``."""
        if not name:
            return self.entries is not None
        return any(name in names for names in (self.methods, self.fields, self.returns, self.functions, self.typed))

    def stands_in(self, ann: Any) -> dict[str, Any]:
        """What stands for the type parameters that an annotation in this type names, of those around it."""
        named = _type_parameters_in(ann) if self.stands else {}
        return {name: ty for name, (parameter, ty) in self.stands.items() if name in named and named[name][0] == parameter}

    def hides(self, name: str) -> bool:
        """Whether a member is ``private`` or ``protected``: only the class itself can name it."""
        for member in self.body.named_children if self.body is not None and not self.shape else ():
            if _is_static(member) != (self.whose is not None):
                continue
            named = [member]
            if member_key(member.child_by_field_name("name")) == "constructor":  # ``constructor(private size: number)``
                named = [p for p in _parameters(member) if _text(p.child_by_field_name("pattern") or p) == name]
            elif member_key(member.child_by_field_name("name")) != name:
                continue
            if any(c.type == "accessibility_modifier" and _text(c) != "public" for one in named for c in one.children):
                return True
        return False

    def side(self, how: str) -> ClassInfo:
        """Where the members are of a value whose type is ``(how, this class)``: the class can have one of the same name as its objects."""
        return self.itself if how == "static" and self.itself is not None else self

    def of_this(self, this: Any) -> ClassInfo:
        """Where the members are of a ``this`` that stands in the class."""
        return self.side(_side_of(this))

    def also(self, other: ClassInfo) -> None:
        """Takes the members of another declaration of the same name: TypeScript joins an interface with one, and with a class."""
        members: list[tuple[dict[str, Any], dict[str, Any]]] = [
            (self.methods, other.methods),
            (self.fields, other.fields),
            (self.returns, other.returns),
            (self.typed, other.typed),
        ]
        for mine, more in members:
            for name, what in more.items():
                mine.setdefault(name, what)
        for name, functions in other.functions.items():
            self.functions.setdefault(name, []).extend(functions)
        self.entries = self.entries or other.entries
        self.itself = self.itself or other.itself
        if self.shape:
            self.parts = [*self.parts, *other.parts]


class _MemberInstallation(NamedTuple):
    root: int
    keys: list[str]
    direct: bool
    scope: int | None
    objects: tuple[tuple[int, int], ...]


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
    require_imports: set[str] = field(default_factory=set)  # TypeScript import-equals declarations
    own_require: bool = False  # its ``require`` is a declaration of the file, not the module loader
    decls: dict[str, str] = field(default_factory=dict)  # top-level name -> graph node id
    classes: dict[str, ClassInfo] = field(default_factory=dict)
    descriptions: dict[str, ClassInfo] = field(default_factory=dict)  # constant id -> fields of its described object
    class_infos: dict[int, ClassInfo | None] = field(default_factory=dict)  # byte where a class begins -> what ``class_info`` made of it
    variables: dict[str, tuple[Any, Any]] = field(default_factory=dict)  # top-level name -> (annotation, value)
    taken: dict[str, tuple[Any, Any]] = field(default_factory=dict)  # name -> the pattern and the value it is taken from
    returns: dict[str, Any] = field(default_factory=dict)  # top-level function name -> return annotation
    nested: dict[tuple[int | None, str], str] = field(default_factory=dict)  # (line, name) inside a function -> node id
    members: dict[tuple[int | None, str], str | None] = field(default_factory=dict)  # the same for a returned object's functions
    handed: dict[tuple[int | None, int], str] = field(default_factory=dict)  # (line, column) of a function that a call gets -> node id
    assigned_functions: dict[tuple[int, int], str] = field(default_factory=dict)  # a function installed by an assignment
    mutable_functions: dict[str, dict[tuple[int, int], str]] = field(default_factory=dict)  # name -> declaration place -> binding
    function_bindings: set[str] = field(default_factory=set)  # binding symbols whose functions may be supplied by assignments
    class_values: dict[tuple[int, int], str] = field(default_factory=dict)  # (line, column) of a class that is written as a value -> node id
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
    installations: dict[str, list[_MemberInstallation]] = field(default_factory=dict)
    named_installations: dict[str, list[str]] = field(default_factory=dict)
    prototype_names: set[str] = field(default_factory=set)
    nested_installation_scopes: set[int] = field(default_factory=set)
    commonjs_members: dict[str, Node] | None = None
    commonjs_object: tuple[Node | None, list[Node], bool] | None = None
    commonjs_receiver_bodies: dict[str, Node] | None = None
    installed_values: dict[str, Node] = field(default_factory=dict)
    installed_members: dict[tuple[Any, ...], list[str]] | None = None
    installed_value_offsets: dict[int, str | None] = field(default_factory=dict)
    installed_objects: dict[tuple[Any, ...], dict[int, bool]] = field(default_factory=dict)
    uncertain_installations: set[str] = field(default_factory=set)
    installed_receivers: dict[str, list[Any]] = field(default_factory=dict)
    installed_bases: dict[tuple[Any, ...], Any] = field(default_factory=dict)
    commonjs: CommonJS | None = None
    bound: dict[str, tuple | None] = field(default_factory=dict)  # what ``bind_module_name`` answered


class _Symbols(NamedTuple):
    """The symbols of one file, as its walkers look for them."""

    lines: list[bytes] | None  # of the file, where a column is not the same in bytes and in characters
    spans: list[tuple[int, int, str]]  # first line, last line, symbol
    around: dict[int, str]  # line -> the innermost symbol there, filled by ``symbol_at``
    kinds: dict[str, NodeKind]
    functions_at: dict[tuple[int, str], str]  # (line, name) -> symbol


class _InitializerDependency(NamedTuple):
    module: Module
    function: Node
    parameters: tuple[int | None, ...]


def _constructions(graph: KnowledgeGraph) -> tuple[set[str], list[Edge]]:
    """The classes constructed by the current calls, and the constructor links from the last pass."""
    classes: set[str] = set()
    links: list[Edge] = []
    for edge in graph.get_edges(edge_type=EdgeType.CALLS):
        meta = edge.metadata or {}
        if meta.get("language") != "typescript":
            continue
        if meta.get("call_kind") in ("new", "super"):
            classes.add(edge.target_id)
        if meta.get("resolution_tier") == "constructor_init":
            links.append(edge)
    return classes, links


def known_constructors(graph: KnowledgeGraph, changed: set[str]) -> dict[str, str | None]:
    """Before invalidation, a constructed class without a link is a known miss. An unused class tells us nothing.
    Exclude classes that can see a change through their imports."""
    classes, links = _constructions(graph)
    targets = {edge.source_id: edge.target_id for edge in links}
    kept: dict[str, str | None] = {}
    for key in classes:
        node = graph.get_node(key)
        if node is None or node.file_path in changed:
            continue
        kept[key] = targets.get(key)
    return kept


class TsCallTracer:
    """Resolves call sites in a frontend build, or reads the same types at their paths in a review graph."""

    def __init__(
        self,
        graph: KnowledgeGraph,
        frontend_root: Path,
        *,
        real_paths: bool = False,
        repository: RepositoryFiles | None = None,
        source: Callable[[str], bytes | None] | None = None,
    ) -> None:
        from pipeline import ts_import_resolver as tsr
        from pipeline.ts_parser import replaces_require

        self.graph = graph
        self.root = frontend_root
        self._source = source
        self._replaces_require = replaces_require
        self.mount = "" if real_paths else ts_mount(graph)
        self.note_prefix = note_prefix(graph)
        self._real_paths = real_paths
        self.modules: dict[str, Module | None] = {}
        self._targets: dict[tuple[str, str, str | None], Module | None] = {}
        self._exported: dict[tuple[str, str, bool, bool], tuple | None] = {}
        self._types: dict[tuple, Any] = {}  # what worked_out found
        self._copied_parts: dict[tuple[str, Extent], tuple[dict[str, list[tuple[int, Node]]], list[tuple[int, Node]]]] = {}
        self._plain_copy_keys: dict[tuple[str, Extent], tuple[str, ...] | None] = {}
        self._part_ends: dict[tuple[ClassInfo, Extent], list[tuple[_Without, list[Any], bool]]] = {}  # see `_ends_of_part`
        self._arguments: dict[tuple[Any, ...], Any] = {}  # what `_as_argument` made of a type and of what stands for the names in it
        self._texts: dict[tuple[Any, ...], tuple[dict[str, bool], list[tuple[_Type, bool]]]] = {}  # see `_names_of`
        self._arguments_now: dict[tuple[Any, ...], Any] = {}  # the same by place, while the arguments of one type are being read
        self._applied: dict[tuple[Any, ...], ClassInfo] = {}  # what `with_arguments` made at a place that names nothing of what is given
        self._in_hand: dict[tuple, int] = {}  # what is being worked out, outermost first
        self._namespace_members_in_hand: set[tuple[str, str, str]] = set()
        self._open: dict[tuple, int] = {}  # found, but part of a circle with one that is still being worked out
        self._low = _MAX_ASKED  # the outermost of those that something asked for since
        self._tables: dict[str, _Symbols] = {}  # file -> what its walkers ask about its symbols
        self._on_base: dict[tuple[ClassInfo, ClassInfo], ClassInfo] = {}
        self._bases_asked: dict[str, dict[str, set[int]]] = {}
        self.bases_given: dict[str, set[tuple[str, int, str]]] = defaultdict(set)  # file -> what BASES_GIVEN says of it
        self._declared: dict[str, dict[str, Any]] = {}  # file -> the functions and variables that it declares at its top
        self._given: dict[str, Any] = {}  # path of a component -> the type of what it is given
        self.namesakes: dict[str, list[str]] = {}  # method -> all of its name in the same class, where it is not the only one
        self._set_on_this: dict[ClassInfo, dict[str, list[Any]]] = {}
        # What is found out inside a file, by its path: it goes when the file is through, see `_through`
        self._checks: dict[str, dict[tuple[str, ...], list[Check]]] = {}
        self._marks: dict[str, Marks] = {}
        self._blocks: dict[str, dict[int, tuple[dict[str, Any], dict[str, int]]]] = defaultdict(dict)  # block -> see `_Walker.block_scope`
        self._flows: dict[str, dict[tuple[Extent, str], Flow]] = defaultdict(dict)
        self._bound: dict[str, dict[tuple[str, int, int], dict[str, int | None]]] = defaultdict(dict)
        self._annotated: dict[tuple[str, int, int, str], Any] = {}  # place of a written type -> the type
        self._added: dict[tuple, list[Any]] = {}  # (path, scope, name of a list) -> the types of what is put into it
        self._filled: dict[tuple, tuple[Any, Any]] = {}  # the same key -> the type of the list alone, and with what is put into it
        self._class_nodes: dict[str, dict[str, Any]] = {}  # path -> node id -> the class, or its place inside a function
        self._function_types: dict[tuple, list[tuple[Module, Node | None]]] = {}
        self._shapes: dict[tuple[Any, ...], ClassInfo] = {}
        self._with_defaults: dict[ClassInfo, ClassInfo] = {}
        self.stand_in_types: weakref.WeakSet[_Stands] = (
            weakref.WeakSet()
        )  # those with a type that is written with others: it can lead back to them
        self.constants: set[str] = set()
        self.late_exports: set[str] = set()
        self.nodes_by_file: dict[str, list] = defaultdict(list)
        self.no_commonjs_receiver: set[str] = set()
        self.has_nested_installations = False
        self.prototype_names: set[str] = set()
        self._initializer_shapes: dict[tuple[str, int], set[tuple[int, int]]] = {}
        self._callable_walkers: dict[str, _Walker] = {}
        self.described_keys: set[str] = set()
        self.named_value_keys: set[str] = set()
        self._external_keys: set[str] = set()
        self._external_fields: dict[str, GraphNode] = {}
        self._old_external_fields: set[str] = set()
        self._function_nodes: dict[str, dict[str, Node]] = {}
        mounted = None
        if not real_paths:
            # Use the resolver's source files. A Python file may share the mount with a TS file.
            self.resolver = tsr.LOADED.pop(Path(frontend_root).resolve(), None) or tsr.module_resolver(graph, frontend_root)
            if self.mount:
                mounted = {self.mount + path for path in self.resolver.files}
        source_files = []
        for node in graph.iter_nodes():
            if real_paths:
                if node.kind == NodeKind.FOLDER or not node.id.startswith(f"{node.file_path}:") or not is_ts(node):
                    continue
                if node.kind == NodeKind.FILE:
                    source_files.append(node.file_path)
            elif mounted is not None and node.file_path not in mounted:
                continue
            if node.kind == NodeKind.CONSTANT:
                self.constants.add(node.id)
                if (node.metadata or {}).get(LATE_VALUE_EXPORT):
                    self.late_exports.add(node.id)
            self.nodes_by_file[node.file_path].append(node)
            if node.kind == NodeKind.FILE and (node.metadata or {}).get(NO_COMMONJS_RECEIVER):
                self.no_commonjs_receiver.add(node.file_path)
            for row in (node.metadata or {}).get(MEMBER_INSTALLATIONS, ()):
                if len(row) > 5 and row[5]:
                    self.has_nested_installations = True
                if row[4] is None and len(row[1]) == 2 and row[1][0] == "prototype":
                    self.prototype_names.add(row[1][1])
            metadata = node.metadata or {}
            if keys := metadata.get(EXTERNAL_LITERAL_KEYS):
                self._external_keys.update(row[0] for row in keys)
            if node.kind == NodeKind.FIELD:
                if is_external_literal(node):
                    self._old_external_fields.add(node.id)
                elif description_owner(node) is not None:
                    self.described_keys.add(node.name)
                    self.named_value_keys.add(node.name)
                elif isinstance(owner := metadata.get("owner"), str) and owner.endswith(f":{NodeKind.ENUM}"):
                    self.named_value_keys.add(node.name)
        self._described_members = bool(self.described_keys)
        if real_paths:
            self.resolver = tsr.ModuleResolver(frontend_root, source_files, repository=repository, source=source)
        # (file, name) -> each use in its value, how sure and where: of a symbol, or of a name that is none
        self.built: dict[tuple[str, str], list[_Use]] = defaultdict(list)
        self.behind: dict[tuple[tuple[str, str], bool], dict[str, float]] = {}  # the symbols a name is made with
        # (user, (file, name) of a module-level name) -> where the user reads it. Most lead to no link, so the places wait until one does
        self.reads: dict[tuple[str, tuple[str, str]], list[_Read]] = defaultdict(list)
        self.walked: set[str] = set()
        self.asked_again: set[str] = set()  # files that an update leaves as they are, and whose requests it has read again
        self.called: dict[tuple[str, str], list[Place]] = defaultdict(list)  # (caller, what it calls, renders or uses as a hook) -> where
        self.own_built: dict[str, set[tuple[int, int]]] = {}  # class -> the places where a field of its own builds one
        self.used: list[tuple[_Place, str, str, float]] = []  # (where, user, symbol, confidence) for a name used as a value
        for e in graph.iter_edges() if not real_paths else ():
            if e.type in (EdgeType.CALLS, EdgeType.RENDERS, EdgeType.USES_HOOK):
                if mounted is not None and ((source_node := graph.get_node(e.source_id)) is None or source_node.file_path not in mounted):
                    continue
                self.called[e.source_id, e.target_id] += places_of(e.metadata)
        self.guessed_ways = self._guessed_ways()
        self.stats: Counter = Counter()
        self.requests = Requests(self)
        self.loads = Loads(self)
        self.given = Given(self)
        self.sends = Sends(self)
        self._asked: dict[str, dict[tuple[str, str], bool | list[str]]] = {}  # file -> what ASKED_OF_SETTINGS says of it

    # -- modules ---------------------------------------------------------------------------------------------------

    def module(self, path: str) -> Module | None:
        if path in self.modules:
            return self.modules[path]
        self.modules[path] = None
        from pipeline.ts_parser import parse_file

        # Parsed earlier in this build: the very tree the graph's definitions came from. Re-reading the file to
        # compare cost one open per file (0.1 s on 510 files) and could only disagree if it changed mid-build.
        files = typescript_files()
        handover = files.pop(path, None) if files is not None and not self._real_paths else None
        parsed, marks = handover if handover is not None else (None, None)
        if parsed is None:
            name = self.relative(path)
            try:
                source = self._source(name) if self._source is not None else read_source(self.root / name)
            except OSError:
                return None
            if source is None:
                return None
            parsed = parse_file(path, source)
        m = Module(path=path, tree=parsed.tree, source=parsed.source, typed=parsed.typed, code=parsed.code)
        self._index(m, marks)
        self.modules[path] = m
        return m

    def _index(self, m: Module, marks: dict[str, list[Node]] | None) -> None:
        ranked: dict[str, tuple[int, str]] = {}
        methods: dict[str, dict[str, str]] = defaultdict(dict)
        numbered: list[tuple[int, str, str, str]] = []
        installed_at: dict[str, int] = {}
        for n in self.nodes_by_file.get(m.path, ()):
            for start, keys, exported, direct, scope_at, *places in (n.metadata or {}).get(MEMBER_INSTALLATIONS, ()):
                locations = tuple(tuple(item) for item in places[0]) if places else ()
                offset = places[1] if len(places) > 1 else self._assigned_member_offset(m, start, keys)
                if offset is not None:
                    body = member_body(n) or n.id
                    if m.installed_value_offsets.setdefault(offset, body) != body:
                        m.installed_value_offsets[offset] = None
                m.installations.setdefault(n.id, []).append(_MemberInstallation(start, keys, direct, scope_at, locations))
                if not direct:
                    m.uncertain_installations.add(n.id)
                if scope_at is None and len(keys) == 2 and keys[0] == "prototype":
                    m.prototype_names.add(keys[1])
                if scope_at is not None and locations:
                    m.nested_installation_scopes.add(scope_at)
                if exported and "accessor" not in (n.metadata or {}):
                    m.named_installations.setdefault(exported, []).append(n.id)
                    installed_at[exported] = max(start, installed_at.get(exported, -1))
            if (owner := description_owner(n)) is not None:
                if n.id not in self._old_external_fields:
                    if owner not in m.descriptions:
                        m.descriptions[owner] = ClassInfo(module=m, name="", node_id=None, shape=True, described=True)
                    described = m.descriptions[owner]
                    described.fields[n.name] = ("", None)
                    described.declared[n.name, False] = n.id
            if (assigned_at := (n.metadata or {}).get(ASSIGNED_FUNCTION_AT)) is not None:
                m.assigned_functions[assigned_at[0], assigned_at[1]] = n.id
                m.function_bindings.add(n.id)
            if (mutable_at := (n.metadata or {}).get(MUTABLE_FUNCTION_AT)) is not None:
                m.mutable_functions.setdefault(n.name, {})[mutable_at[0], mutable_at[1]] = n.id
                m.function_bindings.add(n.id)
            if (written_at := (n.metadata or {}).get("written_at")) is not None:
                m.class_values[written_at[0], written_at[1]] = n.id
                if "nested_in" in (n.metadata or {}):
                    continue
            if n.kind == NodeKind.METHOD:
                qual = n.id[len(m.path) + 1 :].rsplit(":", 1)[0]
                cls, _, meth = qual.rpartition(".")
                methods[cls].setdefault(meth, n.id)
                number, _, shared = _numbered(meth)
                if number:
                    numbered.append((number, cls, shared, n.id))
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
        if marks is None:
            marks = marked(m.tree)
        later = self._latest_named_export_writes(m, marks.get("assigned", ())) if installed_at else {}
        for name, symbols in m.named_installations.items():
            if len(symbols) != 1 or symbols[0] in m.uncertain_installations or later.get(name, -1) > installed_at[name]:
                continue
            key, symbol = f"module.exports.{name}", symbols[0]
            m.decls[key] = symbol
            if (body := self.installed_body(m, symbol)) is not None:
                m.installed_values[key] = body

        m.own_require = self._replaces_require(m.tree.root_node)
        if m.typed:  # in JavaScript ``a < b > (c)`` compares
            m.prefixed = prefixed(marks.get("call", []))
        for target in marks.get("assigned", []):
            _pattern_names(_unwrap(target), names := set[str]())
            for name in names:
                m.assigned.setdefault(name, []).append(target.start_byte)
            if target.parent is not None and target.parent.type in _ASSIGNS and (found := _member_written(target)):
                m.written.setdefault(found[0], []).append((target.start_byte, found[1], None))
        m.checks = marks.get("check", [])
        for call in marks.get("writer", []):
            target = _unwrap(next(iter(_arguments(call)), None))
            if target is not None and target.type in ("identifier", "this"):
                m.written.setdefault(_text(target), []).append((call.start_byte, None, call))
        for writes in m.written.values():
            writes.sort(key=itemgetter(0))

        for child in m.tree.root_node.children:
            if child.type == "ERROR":
                continue
            if child.type == "import_statement":
                self._index_import(m, child)
            elif child.type == "export_statement":
                self._index_export(m, child)
            else:
                self._index_declaration(m, child)
        for name in _var_names(m.tree.root_node):  # a ``var`` in a block is a name of the whole file
            m.variables.setdefault(name, (None, None))
        m.functions.update((name, [node]) for name, node in m.installed_values.items())
        m.imports.update((_text(name), (module, "*")) for name, module, _ in modules_in_types(m.tree, m.source))
        if m.component:  # the file itself is what an import of it gives
            m.decls["default"], m.exports["default"], m.has_esm = m.component, ("local", "default"), True

    def _latest_named_export_writes(self, module: Module, targets: Iterable[Node]) -> dict[str, int]:
        """A later write that isn't a function installation can still replace an exported member."""
        latest: dict[str, int] = {}
        anchors: dict[Node, Node] = {}

        @cache
        def binding_of(anchor: Node, name: str) -> Node | None:
            return self.scope_around(module, anchor, name)

        for target in sorted(targets, key=lambda node: (node.start_byte, -node.end_byte)):
            if target.type not in ("member_expression", "subscript_expression"):
                continue
            root, keys = _member_path(target)
            name = _text(root)
            if name == "module" and keys[:1] == ["exports"]:
                keys = keys[1:]
            elif name != "exports":
                continue
            if len(keys) != 1 or keys[0] not in module.named_installations:
                continue
            if target not in anchors and (site := target.parent) is not None and site.type == "assignment_expression":
                sites, _ = assignment_spine(site)
                for inner in sites:
                    if (left := inner.child_by_field_name("left")) is not None:
                        anchors[left] = site
            if binding_of(anchors.get(target, root), name) is None:
                latest[keys[0]] = max(root.start_byte, latest.get(keys[0], -1))
        return latest

    @staticmethod
    def _assigned_member_offset(module: Module, start: int, keys: list[str]) -> int | None:
        """Recover the value location from an assignment installation's recorded receiver."""
        at = module.tree.root_node.descendant_for_byte_range(start, start + 1)
        while at is not None and at.start_byte == start:
            if at.type == "assignment_expression":
                left = at.child_by_field_name("left")
                if left is None or _member_path(left)[1] != keys:
                    return None
                value = _unwrap(at.child_by_field_name("right"))
                return value.start_byte if value is not None else None
            at = at.parent
        return None

    def _index_import(self, m: Module, stmt: Any) -> None:
        if (required := require_alias(stmt)) is not None:
            name, source = required
            local = _text(name)
            m.imports[local] = (_text(source).strip("'\""), "*")
            m.required.add(local)
            m.require_imports.add(local)
            return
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

    def _index_export(self, m: Module, stmt: Any) -> None:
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
            for name in self._index_declaration(m, decl):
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
            elif value is not None and value.type == "class" and not is_made:  # ``export default class extends Shop {}``
                self._name_class(m, "default", value)
                m.exports["default"] = ("local", "default")
            elif value is not None and value.type == "object" and not is_made:  # as after ``const lib = { ... }``
                m.variables["default"] = (None, value)
                m.exports["default"] = ("local", "default")

    def _name_class(self, m: Module, name: str, value: Any) -> None:
        """A class that is written as a value is known in its file by the name of what holds it."""
        info = self.class_info(m, value)
        if info is not None:
            m.classes[name] = info
            if info.node_id is not None:
                m.decls[name] = info.node_id

    def _index_declaration(self, m: Module, decl: Any) -> list[str]:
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
            info = self.class_info(m, decl)
            if info is None:
                return []
            if (first := m.classes.get(info.name)) is not None and first.shape:  # ``interface Shop { ... }`` above ``class Shop``
                info.also(first)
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
                    if fn is not None and fn.type == "class":
                        self._name_class(m, n, fn)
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
                            if val is not None and val.type == "identifier" and (prop := _pattern_key(key)) is not None:
                                m.imports[_text(val)] = (spec, prop)
                                m.required.add(_text(val))
            return names
        if t in ("interface_declaration", "type_alias_declaration"):
            m.types[_text(decl.child_by_field_name("name"))] = decl.child_by_field_name("body") or decl.child_by_field_name("value")
            info = self.shape_info(m, decl)
            if info is not None and (first := m.classes.setdefault(info.name, info)) is not info:
                first.also(info)
            return [_text(decl.child_by_field_name("name"))]
        if t == "enum_declaration":
            return [_text(decl.child_by_field_name("name"))]
        return []

    def shape_info(self, m: Module, decl: Any) -> ClassInfo | None:
        """An interface or object type alias: its property types, and in ``typed`` the members that may be functions."""
        name = _text(decl.child_by_field_name("name"))
        body = decl.child_by_field_name("body") if decl.type == "interface_declaration" else decl.child_by_field_name("value")
        while body is not None and body.type == "generic_type" and (args := body.child_by_field_name("type_arguments")) is not None:
            whole = body.child_by_field_name("name")
            if not self.is_builtin(m, whole) or _text(whole) not in builtin.SAME_MEMBERS:
                break
            body = args.named_children[0]  # ``Readonly<{ create(): Node }>`` has the members that are written in it
        if not name or body is None or body.type not in ("object_type", "interface_body", "intersection_type"):
            return None
        info = ClassInfo(module=m, name=name, node_id=None, shape=True, methods=dict(m.methods.get(name, {})), declaration=decl)
        self._read_shape(info, body)
        for h in decl.named_children:
            if h.type == "extends_type_clause":
                info.parts = [b for b in h.named_children if b.type != "comment"]
        return info

    def shape_in_place(self, m: Module, body: Any, given: _Given | None = None) -> ClassInfo:
        """An object type written where it is used (``{ store }: { store: Store }``). *given*: what a call gives the type parameters in it;
        the same types make the same one again, and inside many others nothing is known of them, so that ``x = boxed(x)`` ends."""
        stands: dict[str, tuple[Any, Any]] = {}
        for name, held in given.names.items() if given is not None else ():
            each = [node.ty for _, node, _ in held.types.values() if isinstance(node, _Known)]
            if len(each) == 1 and name in (named := _type_parameters_in(body)):
                stands[name] = (named[name][0], each[0])
        depth = 1 + max((_depth(ty) for _, ty in stands.values()), default=-1)
        if depth > _MAX_HELD:
            stands, depth = {name: (parameter, None) for name, (parameter, _) in stands.items()}, 1
        key = (m.path, body.start_byte, *((name, _as_key(ty)) for name, (_, ty) in sorted(stands.items(), key=lambda each: each[0])))
        if key not in self._shapes:
            self._shapes[key] = ClassInfo(module=m, name="", node_id=None, shape=True, stands=stands, depth=depth)
            self._read_shape(shape := self._shapes[key], body)
            if shape.typed and (owner := m.classes.get(alias_of(next(iter(shape.typed.values()))))) is not None:
                shape.methods = owner.methods  # ``type Store = Omit<{ get(): number }, "drop">``: symbols of the Store, which may come later
        return self._shapes[key]

    @staticmethod
    def _read_shape(info: ClassInfo, body: Any) -> None:
        if body.type in ("intersection_type", "generic_type", *_TYPE_NAMES):  # the last two for ``Omit<Box, "size">`` and a name for it
            parts = _joined_types(body) if body.type == "intersection_type" else [body]
            written = [p for p in parts if p.type == "object_type"]
            info.joined, info.parts = True, [p for p in parts if p not in written[:1]]
            body = written[0] if written else None
        for p in body.named_children if body is not None else ():
            if p.type == "property_signature":
                pname, ann = p.child_by_field_name("name"), p.child_by_field_name("type")
                if pname is not None and ann is not None:
                    info.fields[member_key(pname)] = ("ann", ann)
                    info.typed.setdefault(member_key(pname), p)
                elif pname is not None:
                    info.fields.setdefault(member_key(pname), ("", None))
            elif p.type == "method_signature":
                name_node = p.child_by_field_name("name")
                info.fields.setdefault(member_key(name_node), ("method", None))
                info.typed.setdefault(member_key(name_node), p)
                info.functions.setdefault(member_key(name_node), []).append(p)
            elif p.type == "index_signature" and (ann := p.child_by_field_name("type")) is not None:
                info.entries = ann.named_children[0]

    def class_info(self, m: Module, decl: Any) -> ClassInfo | None:
        """What is known of a class, wherever it stands: one for each class, whoever asks, so that a question which comes back to it
        is seen to do so."""
        if decl.start_byte not in m.class_infos:
            m.class_infos[decl.start_byte] = self._class_info(m, decl)
        return m.class_infos[decl.start_byte]

    def _class_info(self, m: Module, decl: Any) -> ClassInfo | None:
        name = _text(decl.child_by_field_name("name")) or ("class" if decl.type == "class" else "")
        if not name:
            return None
        node_id, methods = self._symbols_of(m, decl, name)
        info = ClassInfo(module=m, name=name, node_id=node_id, declaration=decl)
        for h in decl.named_children:
            if h.type == "class_heritage":
                for clause in h.named_children:
                    if clause.type == "extends_clause":
                        info.heritage = clause.child_by_field_name("value") or next(iter(clause.named_children), None)
        objects, objects.body = info, (body := decl.child_by_field_name("body"))
        itself = objects.itself = ClassInfo(module=m, name=name, node_id=objects.node_id, heritage=objects.heritage, body=body, whose=objects)
        self.share_out(objects, methods)
        for member in body.named_children if body is not None else ():
            info = itself if _is_static(member) else objects
            if member.type in _CLASS_FIELDS:
                fname = member.child_by_field_name("name") or member.child_by_field_name("property")
                if fname is None:
                    continue
                ann, value = member.child_by_field_name("type"), member.child_by_field_name("value")
                if ann is not None:
                    info.fields[member_key(fname)] = ("ann", ann)
                    info.typed[member_key(fname)] = member
                elif value is not None:
                    info.fields[member_key(fname)] = ("expr", value)
                    fn = _unwrap(value)
                    if fn.type in _FUNCTIONS:
                        info.functions.setdefault(member_key(fname), []).append(fn)
                    if fn.type in _FUNCTIONS and (ret := fn.child_by_field_name("return_type")) is not None:
                        info.returns.setdefault(member_key(fname), ret)
                else:
                    info.fields.setdefault(member_key(fname), ("", None))  # it is there, and nothing says what it holds
            elif member.type == "method_definition" or member.type in _METHOD_SIGNATURES:
                mname = member_key(member.child_by_field_name("name"))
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
            elif member.type == "index_signature" and (ann := member.child_by_field_name("type")) is not None:
                info.entries = member  # it has any name; of what type is not read, for there can be two
        return objects

    def _symbols_of(self, m: Module, decl: Any, name: str) -> tuple[str | None, dict[str, str]]:
        """The symbol that the graph has of a class, and those of its methods."""
        at = decl.start_point.row + 1, decl.start_point.column
        if (node_id := m.class_values.get(at)) is not None:
            return node_id, m.methods.get(node_id[len(m.path) + 1 :].rsplit(":", 1)[0], {})
        if decl.type == "class":
            return None, {}
        around = decl.parent
        if around.type == "export_statement":
            around = around.parent
            if around != m.tree.root_node:  # in a namespace: the methods of that name are those of the file's own class
                return m.decls.get(name), {}
        if around == m.tree.root_node:
            return m.decls.get(name), m.methods.get(name, {})
        node_id = _nested_id(m, decl)
        if node_id is None or self.nodes_of_classes(m).get(node_id) != decl:  # another one of its name stands before it on the line
            return None, {}
        return node_id, m.methods.get(node_id[len(m.path) + 1 :].rsplit(":", 1)[0], {})

    def share_out(self, c: ClassInfo, methods: dict[str, str]) -> None:
        """Gives the methods that the graph has of a class to it and to its objects. ``make#2`` is ``make`` where the first is of the other side."""
        names: dict[bool, set[str]] = {True: set(), False: set()}
        for member in c.body.named_children if c.body is not None else ():
            names[_is_static(member)].add(_member_name(member))
        sides: dict[bool, dict[str, str]] = {True: {}, False: {}}
        for number, name, shared, method in sorted((*_numbered(name), method) for name, method in methods.items()):
            side = sides[self.kind_of(method)[0] or shared in names[True] - names[False]]
            side[name if number and shared in side else shared] = method
        c.methods, c.side("static").methods = sides[False], sides[True]

    @staticmethod
    def _constructor_fields(info: ClassInfo, ctor: Any) -> None:
        params = ctor.child_by_field_name("parameters")
        for p in params.named_children if params is not None else ():
            if p.type in ("required_parameter", "optional_parameter") and any(
                c.type in ("accessibility_modifier", "readonly", "override_modifier") for c in p.children
            ):
                pat, ann, value = (p.child_by_field_name(part) for part in ("pattern", "type", "value"))
                if pat is not None and pat.type == "identifier":
                    info.fields.setdefault(_text(pat), ("ann", ann) if ann is not None else ("expr", value) if value is not None else ("", None))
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
        found = self.resolver.resolve(spec, self.relative(m.path), loaded_by)
        result = self.module(self.mount + found.path) if found is not None else None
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
            home, todo = self.resolver.package_around(self.relative(files[e.target_id])), [files[e.source_id]]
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
        ends = self.relative(source.file_path), self.relative(node.file_path)
        return any(
            source.file_path in files and below(ends[1], home) and not below(ends[0], home) for home, files in self.guessed_ways.items()
        )

    def resolve_export(self, m: Module, name: str, *, declared_only: bool = False, runtime_only: bool = False) -> tuple | None:
        """What ``name`` exported by module ``m`` is: a local name, a namespace, a CommonJS value, or a name exported by a package
        outside the repository. None also where two ``export *`` give different ones. Each
        module is asked once for a name, however many routes lead to it, as in ECMAScript's ResolveExport: barrels that
        export each other double the routes at every step."""
        key = (m.path, name, declared_only, runtime_only)
        if key not in self._exported:
            found: dict[tuple, tuple] = {}
            unseen: set[tuple | None] = set()  # what an ``export *`` that leads out of the repository may give
            asked: set[tuple[str, str, bool]] = set()
            todo = [(m, name, runtime_only)]
            while todo:
                at, wanted, runtime = todo.pop()
                if (at.path, wanted, runtime) in asked:
                    continue
                asked.add((at.path, wanted, runtime))
                step = self._exported_by(at, wanted, declared_only=declared_only, runtime_only=runtime)
                if step is None and wanted != "default" and wanted not in at.exports:
                    for spec in at.stars:
                        if (t := self.target(at, spec)) is not None:
                            todo.append((t, wanted, runtime))
                        else:
                            unseen.add(self.of_package(at, spec, wanted))
                elif step is not None and step[0] in ("from", "cjs_from"):
                    todo.append((step[1], step[2], runtime or step[0] == "cjs_from"))
                elif step is not None:
                    found[_ident(step)] = step
            answers = list(found.values()) or list(unseen)  # a name that no module here has comes from the one that is not here
            self._exported[key] = answers[0] if len(answers) == 1 else None
        return self._exported[key]

    def _exported_by(self, m: Module, name: str, *, declared_only: bool, runtime_only: bool) -> tuple | None:
        """What a module says itself of a name it exports: the binding, or ("from", module, name) where to ask next."""
        e = m.exports.get(name)
        if e is None:
            legacy = self.legacy_export(m, name) if not runtime_only else None
            if declared_only or m.has_esm:
                return legacy
            if not self.commonjs_exports(m).has_exports:
                return self.installed_commonjs_export(m, name) or legacy
            return self.choose_commonjs_export(m, name, legacy)
        if e[0] == "local":
            return self._bound_by(m, e[1])
        t, name = self.target(m, e[1]), "*" if e[0] == "ns" else e[2]
        return self.of_package(m, e[1], name) if t is None else ("ns", t) if name == "*" else ("from", t, name)

    @staticmethod
    def legacy_export(m: Module, name: str) -> tuple | None:
        """The original CommonJS convention of looking for a same-name declaration."""
        if not m.has_esm and name != "default" and name in m.decls:
            return "local", m, name
        return None

    def installed_commonjs_export(self, module: Module, name: str) -> tuple | None:
        if (
            name in module.named_installations
            and (installed := f"module.exports.{name}") in module.decls
            and not self.commonjs_member_paths(module, name)
            and (not self.commonjs_object(module)[2] or self._commonjs_member(module, name) is not None)
        ):
            return "local", module, installed
        return None

    def choose_commonjs_export(self, module: Module, name: str, legacy: tuple | None) -> tuple | None:
        """Refine a legacy binding only when the runtime export supplies evidence for that name."""
        if ("cjs_member", module.path, name) in self._in_hand:
            return self.commonjs_binding(module, name)
        return self.worked_out(
            ("cjs_export_choice", module.path, name, legacy is not None),
            lambda: self._choose_commonjs_export(module, name, legacy),
            retain_cycles=False,
        ) or legacy

    def _choose_commonjs_export(self, module: Module, name: str, legacy: tuple | None) -> tuple | None:
        found = self.commonjs_binding(module, name)
        if found is None:
            return self.installed_commonjs_export(module, name) or legacy
        if found[0] == "cjs_from" and legacy is not None:
            found = self.resolve_export(found[1], found[2], runtime_only=True)
            if found is None:
                return legacy
        if name == "default" or found[0] in ("from", "cjs_from"):
            return found
        installed = self.installed_commonjs_export(module, name) if self._commonjs_member(module, name) is not None else None
        if legacy is None and installed is None:
            return found
        value = self.value_ty(found)
        if value in (_NOTHING, _ABSENT_MEMBER):
            return found
        found = installed or found
        if legacy is None:
            return found
        original = self.value_ty(legacy)
        if (
            original is not None
            and original[0] == "static"
            and self._class_binding_changed(
                original[1],
                include_direct=False,
                known_only=True,
            )
        ):
            return found
        if found[0] == "cjs" and value is not None and value[0] == "one of" and self.commonjs_class_choice(module, name) is not None:
            return "cjs", module, name, False
        if value == original or any(option[0] in ("unknown", "package") for option in _options(value)):
            return legacy
        return found

    def commonjs_class_choice(self, module: Module, name: str) -> Any:
        """Retain the originally declared class when the exported member can still hold it."""
        nominal = module.classes.get(name)
        if nominal is None:
            return None
        return self.worked_out(
            ("commonjs_class_choice", module.path, name), lambda: self._commonjs_class_choice(module, name, nominal), retain_cycles=False
        )

    def _commonjs_class_choice(self, module: Module, name: str, nominal: ClassInfo) -> Any:
        value = self.commonjs_member_value(module, name)
        declared = ("static", nominal)
        if value is None or value[0] != "one of":
            return None
        if declared not in value[1]:
            member = self._commonjs_member(module, name)
            if (
                member is None or member.type not in _READS or _text(member) != name
                or self.scope_of(module, member) is not None or self.commonjs_member_paths(module, name)
            ):
                return None
            # Look at what the binding held at this read, before the object view removed possibly rebound classes.
            value = _Walker(self, module).infer_there(member)
        return (*value[:2], None, declared) if value is not None and value[0] == "one of" and declared in value[1] else None

    def of_package(self, m: Module, specifier: str, name: str) -> tuple | None:
        """``name`` of the package outside the repository that ``specifier`` means in ``m``: ``*`` is all it exports. None
        when the specifier means no package, as an alias to a file that another program generates."""
        return ("package", specifier, name) if self.resolver.is_package(specifier, self.relative(m.path)) else None

    def _bound_by(self, m: Module, name: str) -> tuple | None:
        """As ``_exported_by``, for a module-level name: its own declaration, or what it imports under that name."""
        if name in m.variables and name in m.required and name in m.assigned:
            return "local", m, name  # its reads follow the variable's writes, including the initial require
        if name in m.decls or name in m.classes or name in m.variables:
            if name not in m.imports:
                return ("local", m, name)
        imp = m.imports.get(name)
        if imp is None:
            return ("local", m, name) if name in m.decls else None
        t = self.target(m, imp[0], "require" if name in m.required else None)
        if t is not None and imp[1] == "default":
            if name in m.required and (property_ := self.commonjs_default_property(t)) is not None:
                return property_
            if (property_ := self.compiled_commonjs_default(m, t)) is not None:
                return property_
        if t is not None and imp[1] == "*" and name in m.required:
            return "ns", t, name in m.require_imports
        return self.of_package(m, *imp) if t is None else ("ns", t) if imp[1] == "*" else ("from", t, imp[1])

    def compiled_commonjs_default(self, m: Module, target: Module) -> tuple | None:
        """The default property read by a TypeScript import that compiles to that property access."""
        if not m.typed or target.has_esm or (property_ := self.commonjs_default_property(target)) is None:
            return None
        marker = self._commonjs_member(target, "__esModule")
        word = "__esModule" if marker is not None and marker.type == "true" else ""
        return property_ if self.of_settings(m.path, "commonjsDefault", word) else None

    def namespace_member(self, m: Module, namespace: tuple, name: str) -> tuple | None:
        target = namespace[1]
        default = self.compiled_commonjs_default(m, target) if name == "default" else None
        return default or self.resolve_export(target, name, runtime_only=len(namespace) > 2 and namespace[2])

    def commonjs_default_property(self, module: Module) -> tuple | None:
        """The value of the explicitly written default property of a CommonJS export."""
        if self.commonjs_member_paths(module, "default"):
            return "cjs", module, "default", True
        value = self._commonjs_member(module, "default")
        if value is None:
            return None
        if (
            value.type in _READS and (name := _text(value)) not in module.assigned and name not in module.imports
            and name not in module.mutable_functions
            and value.start_byte not in module.installed_value_offsets
            and (self.scope_of(module, value), name) not in self.block_function_bindings(module)
        ):
            if (bound := self._bound_by(module, name)) is not None:
                return bound
        return "cjs", module, "default", True

    def required_value(self, bound: tuple | None) -> tuple | None:
        """Use the whole export for a callable or a known local value; otherwise keep the named module exports."""
        if bound is None or bound[0] != "ns":
            return bound
        target = bound[1]
        exports = self.commonjs_exports(target)
        if not exports.values:
            return bound
        whole = self.resolve_export(target, exports.whole_import)
        if whole is not None and whole[0] == "local" and exports.flow is not None and any(
            len(exports.flow.member(name)) > 1 for name in exports.flow.local_members
        ):
            return bound
        if whole is not None and whole[0] == "cjs":
            value = self.value_ty(whole)
            return whole if any(item[0] in ("static", "function", "held") for item in _options(value)) else bound
        return whole if whole is not None and whole[0] != "ns" else bound

    def whole_of(self, value: Any) -> Any:
        """Open a required module at an operation that uses the whole value, such as a call or construction."""
        if value is None or value[0] != "ns" or len(value) <= 2:
            return value
        opened = self.required_value(value)
        return self.value_ty(opened) if opened is not value else self.commonjs_value(value[1])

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
        if held is not None and held[0] == "cjs":
            ty = self.value_ty(held)
            chosen = _preferred_class(ty) or ty
            return chosen[1] if chosen is not None and chosen[0] == "static" else None
        return held[1].classes.get(held[2]) if held is not None else None

    def bind_reference(self, m: Module, ref: Any) -> tuple | None:
        """The module-level declaration a type or value reference (identifier, ``ns.C``) names in module ``m``."""
        if ref is None:
            return None
        if ref.type in ("identifier", "type_identifier"):
            b = self.bind_module_name(m, _text(ref))
        elif ref.type in ("member_expression", "nested_type_identifier"):
            parts = _parts(ref)
            b = self.bind_module_name(m, parts[0])
            for p in parts[1:]:
                if b is not None and b[0] in ("ns", "cjs"):
                    b = self.resolve_export(b[1], p)
                elif b is not None and b[0] == "local" and _text(self.whole_export(b[1])) == b[2]:
                    b = self.resolve_export(b[1], p)
                else:
                    b = None
        else:
            return None
        return b if b is not None and b[0] in ("local", "cjs") else None

    def _commonjs_member(self, module: Module, name: str) -> Node | None:
        """The last definite value written to a member of this module's export."""
        if (given := self.commonjs_exports(module).members.get(name)) is not None:
            return given
        return self.indexed_commonjs_members(module).get(name)

    def indexed_commonjs_members(self, module: Module) -> dict[str, Node]:
        if module.commonjs_members is None:
            module.commonjs_members = self._index_commonjs_members(module)
        return module.commonjs_members

    def _index_commonjs_members(self, module: Module) -> dict[str, Node]:
        base, additions, _ = self.commonjs_object(module)
        if base is None:
            direct = [
                value for value in self.commonjs_exports(module).values
                if value is not None and value.type == "object" and _installation_scope(value) == (module.tree.root_node, True)
            ]
            if len(direct) == 1:
                base = direct[0]
        members: dict[str, Node] = {}
        if base is not None and base.type == "identifier" and _text(base) not in module.assigned:
            holder = _text(base)
            assignments: dict[str, list[Node]] = defaultdict(list)
            for assignment in walk_syntax(module.tree.root_node, {"assignment_expression"}, module.tree.language):
                left = _unwrap(assignment.child_by_field_name("left"))
                if left is None or (taken := _taken(left)) is None:
                    continue
                root, prop = taken
                if root is None or _text(root) != holder or self.scope_of(module, root) is not None:
                    continue
                if root.type != "identifier":
                    continue
                assignments[prop].append(assignment)
            for prop, candidates in assignments.items():
                assignment = max(candidates, key=lambda node: node.start_byte)
                scope, direct = _installation_scope(assignment)
                if direct and scope == module.tree.root_node and all(_installation_scope(candidate)[0] == scope for candidate in candidates):
                    if (value := _unwrap(assignment.child_by_field_name("right"))) is not None:
                        members[prop] = value
        for source in (base if base is not None and base.type == "object" else None, *additions):
            if source is None:
                continue
            if source.type != "object":
                members.clear()
                continue
            for part in source.named_children:
                if part.type == "comment":
                    continue
                name, value = self._object_property(part)
                if not name:
                    members.clear()
                elif value is None:
                    members.pop(name, None)
                else:
                    members[name] = value
        return members

    @staticmethod
    def _object_property(part: Node) -> tuple[str, Node | None]:
        if part.type == "shorthand_property_identifier":
            return _text(part), part
        if part.type == "pair":
            return member_key(part.child_by_field_name("key")), _unwrap(part.child_by_field_name("value"))
        if part.type == "method_definition":
            name = member_key(part.child_by_field_name("name"))
            if any(child.type == "get" for child in part.children):
                values = list(returned_by(part))
                return name, values[0] if len(values) == 1 else None
            return name, part if all(child.type != "set" for child in part.children) else None
        return "", None

    def _export_source(self, module: Module, value: Node | None) -> tuple[Node | None, list[Node]]:
        """The object and any sources added by a built-in object operation."""
        if value is not None and value.type == "call_expression":
            operation = self.of_library(module, value.child_by_field_name("function"))
            args = _arguments(value)
            if operation == "Object.assign" and args:
                return _unwrap(args[0]), [_unwrap(source) for source in args[1:]]
            if operation == "Object.freeze" and len(args) == 1 and args[0].type != "spread_element":
                return _unwrap(args[0]), []
        return value, []

    def commonjs_object(self, module: Module) -> tuple[Node | None, list[Node], bool]:
        if module.commonjs_object is None:
            base, additions = self._export_source(module, self.whole_export(module))
            copied = bool(additions) or (base is not None and base.type == "object" and any(p.type == "spread_element" for p in base.named_children))
            module.commonjs_object = base, additions, copied
        return module.commonjs_object

    def commonjs_exports(self, module: Module) -> CommonJS:
        if module.commonjs is None:
            module.commonjs = (
                commonjs_exports(
                    module.tree.root_node, module.variables.keys() | module.decls.keys() | module.imports.keys(),
                    self.marks(module), language=module.tree.language,
                )
                if not module.has_esm and b"exports" in module.source
                else CommonJS((), {})
            )
        return module.commonjs

    def whole_export(self, module: Module) -> Node | None:
        """The value exported whole when all paths give the same expression."""
        return self.commonjs_exports(module).value

    def own_commonjs_read(self, module: Module, place: Node, *, receiver_member: str | None = None) -> Any:
        """The property a file reads through its own CommonJS loader binding."""
        root, keys = _member_path(place)
        name = _text(root)
        if root.type != "identifier" or not (
            (name == "exports" and len(keys) == 1) or (name == "module" and len(keys) == 2 and keys[0] == "exports")
        ) or not keys[-1]:
            return None
        if _uses(place) == (True,):
            return None
        flow = self.commonjs_exports(module).flow
        if flow is None or name in flow.shadowed or self.scope_of(module, root) is not None:
            return None
        property_name = keys[-1] if receiver_member is None else receiver_member
        return self.worked_out(
            ("own_cjs_member", module.path, place.id, receiver_member),
            lambda: self._own_commonjs_read(module, name, property_name, place, through_receiver=receiver_member is not None),
        )

    def _own_commonjs_read(self, module: Module, receiver: str, name: str, place: Node, *, through_receiver: bool) -> Any:
        flow = self.commonjs_exports(module).flow
        assert flow is not None
        values = []
        states = flow.own_member(receiver, name, place, through_receiver=through_receiver)
        for held in sorted(states, key=lambda value: (value.node.start_byte if value.node else -1, value.how)):
            if held.how == "whole":
                present, value = self.copied_commonjs_property(module, held.node, name)
                values.append(_ABSENT_MEMBER if present is False else value)
            elif held.how in ("nothing", "loader_object"):
                values.append(_ABSENT_MEMBER)
            else:
                values.extend(self._commonjs_write_values(module, held, name))
        return _agreed(values) or _UNKNOWN

    def required_module(self, module: Module, ref: Any) -> Module | None:
        """The project module read by the local CommonJS loader."""
        if not _is_require(ref) or module.own_require or self.scope_of(module, ref.child_by_field_name("function")) is not None:
            return None
        spec = _require_spec(ref)
        return self.target(module, spec, "require") if spec else None

    def whole_module(self, module: Module, ref: Any) -> tuple | None:
        """The binding of a literal require call that takes CommonJS exports."""
        if (target := self.required_module(module, ref)) is None:
            return None
        holder = ref.parent
        if holder is not None and holder.type == "variable_declarator":
            pattern = holder.child_by_field_name("name")
            names: set[str] = set()
            if pattern is not None and pattern.type == "object_pattern":
                _pattern_names(pattern, names)
                if names and all(name in module.required for name in names) and _function_around(ref).type == "program":
                    return None  # these names already have import bindings
        exports = self.commonjs_exports(target)
        if not exports.has_exports:
            return None
        namespace = ("ns", target, True)
        value = self.required_value(namespace)
        inferred = self.value_ty(value)
        return namespace if inferred is not None and inferred[0] == "obj" else value

    def commonjs_reexport(self, module: Module, value: Node | None) -> Module | None:
        if (target := self.required_module(module, value)) is not None:
            return target
        if value is not None and value.type == "identifier" and (local := _text(value)) in module.required and local not in module.assigned:
            received = self._bound_by(module, local)
            return received[1] if received is not None and received[0] == "ns" else None
        return None

    def commonjs_binding(self, module: Module, name: str) -> tuple | None:
        exports = self.commonjs_exports(module)
        if name != "default" and self.commonjs_member_paths(module, name):
            return "cjs", module, name
        whole = self.whole_export(module)
        value = self.commonjs_object(module)[0] if name == "default" else self._commonjs_member(module, name)
        if name == "default" and self.commonjs_reexport(module, whole) is not None:
            if exports.members or self.indexed_commonjs_members(module):
                return "cjs", module, name
        if value is not None:
            if value.type in _READS:
                local = _text(value)
                if (self.scope_of(module, value), local) in self.block_function_bindings(module):
                    return "cjs", module, name
                if (
                    local not in module.assigned and local not in module.mutable_functions
                    and value.start_byte not in module.installed_value_offsets
                    and (bound := self._bound_by(module, local)) is not None
                ):
                    if (
                        bound[0] == "local"
                        and (declared := module.classes.get(local)) is not None
                        and self._class_binding_changed(declared)
                    ):
                        return "cjs", module, name
                    if bound[0] == "ns" and local in module.required and self.commonjs_exports(bound[1]).values:
                        return "from", bound[1], "default"
                    return bound
            if (target := self.required_module(module, value)) is not None:
                imported = self.commonjs_exports(target).whole_import
                return ("ns", target, True) if imported == "*" else ("from", target, imported)
            if name == "default" and value.type == "class":
                self._name_class(module, "module.exports", value)
                return "local", module, "module.exports"
        if name != "default" and value is None:
            if (target := self.commonjs_reexport(module, whole)) is not None:
                return "cjs_from", target, name
            if whole is not None and self.copied_commonjs_property(module, whole, name)[0] is True:
                return "cjs", module, name
        if value is not None or exports.values or (exports.has_exports and name != "default"):
            return "cjs", module, name
        if name == "default" and (exports.members or (exports.flow is not None and exports.flow.writes)):
            return "ns", module, True
        return None

    def expression_value(self, module: Module, given: Node | None) -> Any:
        if given is None:
            return None
        if self.is_nothing(module, given):
            return _NOTHING if given.type == "null" else _ABSENT_MEMBER
        read = _text(given) if given.type in _READS else ""
        scope = self.scope_of(module, given) if read else None
        if read and (scope, read) in self.block_function_bindings(module):
            return None
        if given.start_byte in module.installed_value_offsets:
            symbol = module.installed_value_offsets[given.start_byte]
            return ("held", symbol) if symbol is not None else _UNKNOWN
        walker = _Walker(self, module)
        if given.type in _FUNCTIONS:
            symbol = walker.symbol_of(given)
            return ("held", symbol) if symbol is not None else _NOTHING
        inferred = walker.infer_there(given)
        if read in module.assigned and scope is None:
            declared = module.classes.get(read)
            if declared is not None and not declared.shape:
                nominal = ("static", declared)
                if (
                    all(option in (_UNKNOWN, nominal) for option in _options(inferred))
                    and not self._class_binding_changed(declared, include_direct=False)
                ):
                    flow = self.flow(module, read, module.tree.root_node)
                    reaching = flow.at(given) if flow is not None else None
                    if inferred == nominal and reaching and len(reaching) == 1:
                        (held,) = reaching
                        declaration = (declared.whose or declared).declaration
                        if (
                            declaration is not None
                            and held.how == "declared"
                            and held.node is not None
                            and _unwrap(held.node.child_by_field_name("value")) == declaration
                        ):
                            return nominal
                    if reaching and self._wraps_exported_binding(reaching, read):
                        return nominal
        return self._commonjs_object_value(inferred)

    def _wraps_exported_binding(self, reaching: frozenset[Held], name: str) -> bool:
        """A wrapper that receives the declared class can retain its identity."""
        written = [_unwrap(held.node) for held in reaching if held.how == "set"]
        if not written:
            return False
        for expression in written:
            if expression is not None and expression.type == "binary_expression":
                operator = _text(expression.child_by_field_name("operator"))
                if operator in ("||", "??") and _text(_unwrap(expression.child_by_field_name("right"))) == name:
                    expression = _unwrap(expression.child_by_field_name("left"))
            if (
                expression is None or expression.type != "call_expression"
                or not any(
                    (arg := _unwrap(written_arg)) is not None and arg.type == "identifier" and _text(arg) == name
                    for written_arg in _arguments(expression)
                )
            ):
                return False
        return True

    def commonjs_member_paths(self, module: Module, name: str, *, direct_read: bool = False) -> frozenset[Held]:
        """Reachable explicit property writes and replacements of the entire export."""
        exports = self.commonjs_exports(module)
        flow = exports.flow
        if flow is None or (len(exports.values) <= 1 and not {name, ""}.intersection(flow.writes.keys() | flow.local_members.keys())):
            return frozenset()
        states = flow.member(name)
        if len(states) == 1:
            held = next(iter(states))
            if held.how == "set" or (
                held.how == "copy"
                and not direct_read
                and held.node in flow.local_members.get(name, {})
                and self.commonjs_reexport(module, flow.local_export) is None
            ):
                return frozenset()
        return states

    def commonjs_member_value(self, module: Module, name: str) -> Any:
        return self.worked_out(
            ("cjs_member", module.path, name),
            lambda: self._commonjs_member_value(module, name),
            retain_cycles=False,
        )

    def _commonjs_member_value(self, module: Module, name: str) -> Any:
        if not (states := self.commonjs_member_paths(module, name, direct_read=True)):
            value = self.initial_commonjs_member(module, name)
            if value is not None or not self.commonjs_exports(module).has_exports:
                return value
            walker = _Walker(self, module)
            whole = self.whole_export(module)
            if whole is not None:
                present, value = self.commonjs_whole_member(walker, module, whole, name)
                return _ABSENT_MEMBER if present is False else value
            flow = self.commonjs_exports(module).flow
            return _ABSENT_MEMBER if flow is not None and flow.member(name) == {Held("nothing")} else None
        values = []
        walker = _Walker(self, module)
        flow = self.commonjs_exports(module).flow
        deferred = flow.deferred.get(name, ()) if flow is not None else ()
        during_load = False
        for held in sorted(states, key=lambda item: (item.node.start_byte if item.node is not None else -1, item.how)):
            node = held.node
            if held.how == "nothing":
                continue  # This path supplies no call target.
            before = len(values)
            if held.how == "whole":
                if (target := self.commonjs_reexport(module, node)) is not None:
                    forwarded = self.commonjs_member_value(target, name)
                    if forwarded != _ABSENT_MEMBER:
                        values.append(forwarded)
                else:
                    present, value = self.commonjs_whole_member(walker, module, node, name)
                    if present is not False:
                        values.append(value)
            else:
                values.extend(self._commonjs_write_values(module, held, name))
            during_load |= held not in deferred and len(values) > before
        if deferred and values and not during_load:
            values.append(None)  # The property can first appear after the loader returns.
        values = [value for value in values if value != _ABSENT_MEMBER]
        return _agreed(values) if values else _ABSENT_MEMBER

    def _commonjs_write_values(self, module: Module, held: Held, name: str) -> list[Any]:
        node = held.node
        if held.how == "set":
            return [self.expression_value(module, node)]
        if held.how == "computed":
            return [None, self.expression_value(module, node)]
        if held.how == "getter" and node is not None:
            return [_agreed([self.expression_value(module, result) for result in returned_by(node)])]
        if held.how == "copy":
            value = None
            for source in _arguments(node)[1:]:
                has, incoming = self.copied_commonjs_property(module, _unwrap(source), name)
                if has is True:
                    value = incoming
                elif has is None:
                    value = _agreed([value, incoming])
            return [value]
        return [None]

    def commonjs_whole_member(self, walker: _Walker, module: Module, node: Node | None, name: str) -> tuple[bool | None, Any]:
        """Property of one whole export, including writes through its original binding."""
        while node is not None:
            base, added = self._export_source(module, node)
            if base is None or base == node or any(self.copied_commonjs_property(module, source, name)[0] is not False for source in added):
                break
            node = base
        present, value = self.copied_commonjs_property(module, node, name)
        flow = self.commonjs_exports(module).flow
        already_followed = flow is not None and flow.local_export == node and (
            name in flow.local_members or "" in flow.local_members
        )
        if not already_followed and (object_ := self.requests.object_of(module, node)) is not None:
            changes = self.requests.changes
            if changes.is_written(*object_, name):
                writes = [self.expression_value(origin, given) for origin, given in changes.given(*object_, name)]
                return None, _agreed(([value] if present is not False else []) + (writes or [None]))
        if present is not None or value is not None:
            return present, value
        original = self.expression_value(module, node)
        if original and original[0] == "static" and (declared := walker.declared_method(original, name)[0]) is not None:
            if already_followed:
                return True, ("held", declared)
            writes = self.installed(original, name, possible_bases=True)
            if any(not self.certain_installation(symbol) for symbol in writes):
                return True, _agreed([("held", symbol) for symbol in [declared, *writes]])
        if (value := walker.member_ty(original, name)) is not None:
            return True, value
        if original is not None and original[0] in ("held", "function"):
            return False, None
        if original is not None and original[0] == "class" and original[1].heritage is None and original[1].entries is None:
            return False, None
        return None, None

    def initial_commonjs_member(self, module: Module, name: str) -> Any:
        if (member := self._commonjs_member(module, name)) is not None:
            return self.expression_value(module, member)
        if (copied := self.commonjs_copied_member(module, name)) is not None:
            return copied
        walker = _Walker(self, module)
        value = self.commonjs_value(module)
        if (bound := walker.written_commonjs_member(value, name, exporting=True)) is not None:
            return self.value_ty(bound)
        return walker.member_ty(value, name)

    def commonjs_copied_member(self, module: Module, name: str) -> Any:
        """A member of a CommonJS object written with spread or Object.assign."""
        base, additions, copied = self.commonjs_object(module)
        if not copied:
            return None
        known, candidates = False, []
        for source in (base, *additions):
            has, value = self.copied_commonjs_property(module, source, name)
            if has is True:
                known, candidates = True, [value]
            elif has is None:
                candidates.extend([value, None] if not known else [value])
        return _agreed(candidates)

    def copied_commonjs_property(self, module: Module, source: Node | None, name: str) -> tuple[bool | None, Any]:
        """Whether a source definitely writes a copied key, and the value it may write."""
        if source is None:
            return None, None
        return self.worked_out(("copied_cjs_member", module.path, extent(source), name), lambda: self._copied_commonjs_property(module, source, name)) or (None, None)

    def _copied_commonjs_property(self, module: Module, source: Node, name: str) -> tuple[bool | None, Any]:
        if (object_ := self.requests.object_of(module, source)) is not None:
            origin, literal = object_
            values = []
            for part in self._copied_property_parts(origin, literal, name):
                if part.type == "spread_element":
                    has, value = self.copied_commonjs_property(origin, _unwrap(part.named_child(0)), name)
                    if has is True:
                        return True, _agreed([value, *values])
                    if has is None:
                        values.append(value)
                    continue
                key, value = self._object_property(part)
                if key == name:
                    return True, _agreed([self.expression_value(origin, value), *values])
                if not key and part.type != "comment":
                    values.append(None)
            return (None, _agreed(values)) if values else (False, None)
        if (target := self.required_module(module, source)) is not None and not target.has_esm:
            exports = self.commonjs_exports(target)
            if self.commonjs_member_paths(target, name):
                return None, self.commonjs_member_value(target, name)
            if (member := self._commonjs_member(target, name)) is not None:
                return True, self.expression_value(target, member)
            if exports.members and not exports.values:
                return False, None
            if exports.value is not None and exports.value.type == "object":
                if all(self._object_property(part)[0] for part in exports.value.named_children if part.type != "comment"):
                    return False, None
        return None, None

    def _copied_property_parts(self, origin: Module, literal: Node, name: str) -> Iterator[Node]:
        """The last-to-first writers that can supply this key, including opaque ones."""
        if not name or len(self._in_hand) >= _MAX_ASKED:
            # At the recursion limit a spread that would have no key can still be unresolved.
            yield from reversed(literal.named_children)
            return
        key = origin.path, extent(literal)
        if key not in self._copied_parts:
            named: dict[str, list[tuple[int, Node]]] = defaultdict(list)
            opaque = []
            for index, part in enumerate(reversed(literal.named_children)):
                if part.type == "comment":
                    continue
                if part.type == "spread_element":
                    names = self._plain_spread_keys(origin, _unwrap(part.named_child(0)))
                else:
                    name_of_part = self._object_property(part)[0]
                    names = (name_of_part,) if name_of_part else None
                if names is not None:
                    for part_name in names:
                        named[part_name].append((index, part))
                else:
                    opaque.append((index, part))
            self._copied_parts[key] = named, opaque
        named, opaque = self._copied_parts[key]
        for _, part in merge(named.get(name, ()), opaque, key=itemgetter(0)):
            yield part

    def _plain_spread_keys(self, origin: Module, source: Node | None) -> tuple[str, ...] | None:
        """The keys of a spread's local literal when its own parts all have static names."""
        if source is None:
            return None
        if source.type == "object":
            at, literal = origin, source
        elif source.type == "identifier" and (name := _text(source)) in origin.variables and name not in origin.imports:
            object_ = self.requests.object_of(origin, source)
            if object_ is None:
                return None
            at, literal = object_
        else:
            return None
        key = at.path, extent(literal)
        if key not in self._plain_copy_keys:
            names = tuple(dict.fromkeys(
                self._object_property(part)[0] for part in literal.named_children if part.type != "comment"
            ))
            self._plain_copy_keys[key] = names if all(names) else None
        return self._plain_copy_keys[key]

    def exported_member_value(self, type_: Any, name: str, *, consumer: Module, explicit_only: bool = False) -> Any:
        """A property that the module explicitly put on its exported value."""
        if (location := _object_location(type_)) is not None:
            path, offset = location
            at = self.modules.get(path)
            if at is None or at is consumer or at.commonjs is None:
                return None
            value, _, _ = self.commonjs_object(at)
            if value is not None and value.type == "identifier":
                value = _unwrap(at.variables.get(_text(value), (None, None))[1])
            if value is None or value.type != "object" or value.start_byte != offset:
                return None
            return self.commonjs_written_value(at, name, explicit_only=explicit_only)
        if type_[0] not in ("held", "function", "static"):
            return None
        symbol = type_[1].node_id if type_[0] == "static" else type_[1]
        node = self.graph.get_node(symbol) if symbol is not None else None
        at = self.modules.get(node.file_path) if node is not None else None
        if at is None or at is consumer or at.typed:
            return None
        value, _, _ = self.commonjs_object(at)
        if value is None:
            return None
        if value.type == "identifier":
            exported = at.decls.get(_text(value))
        elif value.type in _FUNCTIONS:
            exported = _run_by_a_call(self.expression_value(at, value))
        else:
            return None
        if exported != symbol:
            return None
        return self.commonjs_written_value(at, name, explicit_only=explicit_only)

    def commonjs_written_value(self, module: Module, name: str, *, explicit_only: bool = False) -> Any:
        """The property written on the CommonJS object, including a property named default."""
        if self.commonjs_member_paths(module, name):
            return self.commonjs_member_value(module, name)
        explicit = self.commonjs_exports(module).members.get(name)
        if explicit is not None:
            return self.expression_value(module, explicit)
        if explicit_only:
            return self.commonjs_copied_member(module, name) if self._commonjs_member(module, name) is None else None
        if (member := self._commonjs_member(module, name)) is None:
            return self.commonjs_copied_member(module, name)
        if name == "default":
            return self.expression_value(module, member)
        return self.value_ty(self.resolve_export(module, name))

    def installed_body(self, module: Module, symbol: str) -> Node | None:
        node = self.graph.get_node(symbol)
        point = (node.metadata or {}).get(ASSIGNED_FUNCTION_AT) if node is not None else None
        if point is None:
            return None
        line, column = point
        found = module.tree.root_node.descendant_for_point_range((line - 1, column), (line - 1, column + 1))
        while found is not None and found.type not in _FUNCTIONS:
            found = found.parent
        return found

    @staticmethod
    def member_identity(ty: Any) -> tuple[Any, ...] | None:
        if ty is None:
            return None
        if ty[0] in ("static", "class"):
            if (sites := _instance_sites(ty)) and len(sites) == 1 and sites[0] is not None:
                return ("object", *sites[0])
            origin = ty[1].node_id
            return (ty[0], origin) if origin is not None else None
        if (location := _object_location(ty)) is not None:
            return ("object", *location)
        if ty[0] in ("held", "function") and ty[1] is not None:
            return ("static", ty[1])
        return None

    def prototype_value(self, ty: Any) -> Any:
        ty = self.whole_of(ty)
        identity = self.member_identity(ty)
        if identity is None or identity[0] != "static":
            return None
        if ty[0] == "static":
            return ("class", ty[1])
        if (fn := self.graph.get_node(identity[1])) is None:
            return None
        return "obj", (fn.file_path, fn.id), {}

    def installed(self, ty: Any, name: str, *, possible_bases: bool = False) -> list[str]:
        on_instances = []
        if sites := _instance_sites(ty):
            for site in sites:
                if site is not None and (at := self.module(site[0])) is not None and at.installations:
                    on_instances.extend(self.member_writes(at).get(("object", *site, name), ()))
            if on_instances and len(sites) == 1:
                return on_instances
            ty = ty[:3]
        identity = self.member_identity(ty)
        if identity is None:
            return on_instances
        pending = [identity]
        inherited = []
        seen = set()
        while pending:
            identity = pending.pop()
            if identity in seen:
                continue
            seen.add(identity)
            origin = identity[1] if identity[0] == "object" else str(identity[1]).rsplit(":", 2)[0]
            at = self.module(origin)
            if at is None:
                continue
            if found := self.member_writes(at).get((*identity, name)):
                inherited.extend(found)
                continue
            base = at.installed_bases.get(identity)
            options = _options(base) if possible_bases else (base,)
            pending.extend(key for option in reversed(options) if (key := self.member_identity(option)) is not None)
        if possible_bases and not (on_instances or inherited) and ty[0] == "obj" and len(ty) > 3:
            return self.installed(ty[3], name, possible_bases=True)
        return list(dict.fromkeys((*on_instances, *inherited)))

    def function_at(self, place: tuple[str, Extent]) -> tuple[Module, Node]:
        """The function at a place that a type names, with the file that it is written in: that was read when the type was made."""
        m = self.module(place[0])
        assert m is not None
        return m, node_at(m.tree.root_node, place[1])

    def held_functions(self, symbol: str) -> list[tuple[Module, Node | None]]:
        """The declarations of a function value whose identity is already known by its graph symbol."""
        node = self.graph.get_node(symbol)
        if node is None or node.kind != NodeKind.FUNCTION or (module := self.module(node.file_path)) is None:
            return []
        if module.decls.get(node.name) == symbol and node.name in module.functions:
            return self.functions_named(("local", module, node.name))
        body = self.installed_body(module, symbol)
        if body is None and module.decls.get(node.name) == symbol:
            body = self._decl_node(module, node.name)
        if body is not None:
            return [(module, body)]
        if node.start_line is None:
            return []
        places = self.worked_out(("held_function_extents", module.path), lambda: self._held_function_extents(module), retain_cycles=False)
        place = places.get(symbol) if places is not None else None
        return [self.function_at((module.path, place))] if place is not None else []

    def _held_function_extents(self, module: Module) -> dict[str, Extent | None]:
        """Index each unambiguous function body once without keeping its syntax node."""
        rows = {node.id: node.start_line - 1 for node in self.nodes_by_file.get(module.path, ()) if node.kind == NodeKind.FUNCTION and node.start_line}
        walker = _Walker(self, module)
        pending = [module.tree.root_node]
        found: dict[str, Extent | None] = {}
        while pending:
            place = pending.pop()
            pending.extend(place.named_children)
            body = _unwrap(place.child_by_field_name("value")) if place.type == "variable_declarator" else place
            if body is None or body.type not in _FUNCTIONS:
                continue
            symbol = walker.symbol_of(body)
            row = rows.get(symbol) if symbol is not None else None
            if symbol is not None and row is not None and place.start_point.row <= row <= place.end_point.row:
                at = extent(body)
                if found.setdefault(symbol, at) != at:
                    found[symbol] = None
        return found

    def callable_value(self, module: Module, value: Node | None) -> tuple[Module, Node] | None:
        """Follow the written body that a value holds, past aliases and a returned closure."""
        found = self._callable_place(module, value)
        return self.function_at(found) if found is not None else None

    def _callable_place(self, module: Module, value: Node | None) -> tuple[str, Extent] | None:
        """The same, as it is kept: by its place."""
        value = _unwrap(value)
        if value is None:
            return None
        if value.type in _FUNCTIONS:
            return (module.path, extent(value)) if value.child_by_field_name("body") is not None else None
        if value.type not in ("identifier", "call_expression"):
            return None
        return self.worked_out(
            ("callable_value", module.path, value.start_byte, value.end_byte),
            lambda: self._callable_value(module, value),
            retain_cycles=False,
        )

    def _callable_value(self, module: Module, value: Node) -> tuple[str, Extent] | None:
        if value.type == "call_expression":
            called = self.callable_value(module, value.child_by_field_name("function"))
            if called is None:
                return None
            source, function = called
            if not _arguments(value) and (body := _unwrap(function.child_by_field_name("body"))) is not None:
                if body.type == "ternary_expression" and self.parameter_slot(source, function, body.child_by_field_name("condition")) == 0:
                    return self._callable_place(source, body.child_by_field_name("alternative"))
            return self.worked_out(
                ("returned_callable", source.path, function.start_byte),
                lambda: self._returned_callable(source, function),
                retain_cycles=False,
            )
        if self.scope_of(module, value) is not None:
            walker = self._callable_walkers.get(module.path)
            if walker is None:
                walker = self._callable_walkers[module.path] = _Walker(self, module)
            held = walker.standing_at(value, lambda: walker.here(value))
            return held[2] if held is not None and held[0] == "function" else None
        binding = self.bind_module_name(module, _text(value))
        if binding is None or binding[0] != "local":
            return None
        _, at, name = binding
        if name in at.assigned:
            return None
        if (given := at.variables.get(name, (None, None))[1]) is not None:
            return self._callable_place(at, given)
        bodies = [body for body in at.functions.get(name, ()) if body.child_by_field_name("body") is not None]
        return (at.path, extent(bodies[0])) if len(bodies) == 1 else None

    def _returned_callable(self, module: Module, function: Node) -> tuple[str, Extent] | None:
        values = iter(self.results(module, function))
        first = self._callable_place(module, next(values, None))
        return first if first is not None and all(self._callable_place(module, value) == first for value in values) else None

    def parameter_slot(self, module: Module, function: Node, ref: Node | None) -> int | None:
        ref = _unwrap(ref)
        if ref is None or ref.type != "identifier" or self.scope_of(module, ref) != function:
            return None
        for index, parameter in enumerate(_parameters(function)):
            if _text(parameter.child_by_field_name("pattern") or parameter) == _text(ref):
                return index
        return None

    def initializer_result(self, module: Module, function: Node) -> tuple[int, int] | None:
        """Formal callback and receiver slots for a factory that returns the object it passes to the callback."""
        key = (module.path, function.start_byte)
        if key not in self._initializer_shapes:
            lookup = ("initializer_shapes", *key)
            shapes = self.worked_out(lookup, lambda: self._initializer_graph(module, function), retain_cycles=False)
            if shapes is None:
                return None
            if lookup in self._types:
                self._initializer_shapes.update(shapes)
            options = shapes[key]
        else:
            options = self._initializer_shapes[key]
        return next(iter(options)) if len(options) == 1 else None

    def _initializer_graph(self, module: Module, function: Node) -> dict[tuple[str, int], set[tuple[int, int]]]:
        """Read each reachable factory once, then propagate its concrete shapes through forwarding calls."""
        shapes: dict[tuple[str, int], set[tuple[int, int]]] = {}
        callers: dict[tuple[str, int], set[tuple[tuple[str, int], tuple[int | None, ...]]]] = defaultdict(set)
        pending = [(module, function)]
        ready: deque[tuple[tuple[str, int], tuple[int, int]]] = deque()
        while pending:
            source, factory = pending.pop()
            key = source.path, factory.start_byte
            if key in shapes or key in self._initializer_shapes:
                continue
            shapes[key] = set()
            for value in self.results(source, factory):
                found = self._initializer_source(source, factory, _unwrap(value))
                if isinstance(found, _InitializerDependency):
                    child = found.module.path, found.function.start_byte
                    callers[child].add((key, found.parameters))
                    if child not in shapes and child not in self._initializer_shapes:
                        pending.append((found.module, found.function))
                elif found is not None and found not in shapes[key]:
                    shapes[key].add(found)
                    ready.append((key, found))
        for child in callers.keys() & self._initializer_shapes.keys():
            ready.extend((child, shape) for shape in self._initializer_shapes[child])
        while ready:
            child, (parameter, receiver) = ready.popleft()
            for key, bindings in callers[child]:
                if parameter < len(bindings) and (own := bindings[parameter]) is not None:
                    shape = own, receiver
                    if shape not in shapes[key]:
                        shapes[key].add(shape)
                        ready.append((key, shape))
        return shapes

    def _initializer_source(self, module: Module, function: Node, value: Node | None) -> tuple[int, int] | _InitializerDependency | None:
        if value is None:
            return None
        if value.type == "call_expression":
            bindings = tuple(self.parameter_slot(module, function, arg) for arg in _arguments(value))
            if any(slot is not None for slot in bindings) and (called := self.callable_value(module, value.child_by_field_name("function"))):
                return _InitializerDependency(*called, bindings)
            return None
        if value.type != "identifier" or (scope := self.scope_of(module, value)) is None:
            return None
        name = _text(value)
        flow = self.flow(module, name, scope)
        held = flow.at(value) if flow is not None else None
        if flow is not None and (held is None or len(held) != 1):
            return None

        def same_value(ref: Node) -> bool:
            ref = _unwrap(ref)
            return (
                ref is not None
                and ref.type == "identifier"
                and _text(ref) == name
                and self.scope_of(module, ref) == scope
                and (flow is None or flow.at(ref) == held)
            )

        for call in walk_syntax(function, {"call_expression"}):
            if _function_around(call) != function or call.start_byte >= value.start_byte:
                continue
            _, direct = _installation_scope(call)
            if not direct:
                continue
            callee = call.child_by_field_name("function")
            args = _arguments(call)
            if (slot := self.parameter_slot(module, function, callee)) is not None:
                for index, arg in enumerate(args):
                    if same_value(arg):
                        return slot, index
            if len(args) == 2 and same_value(args[0]) and self.of_library(module, callee) == "Object.assign":
                second = _unwrap(args[1])
                if second is None or second.type != "identifier":
                    continue
                scope = self.scope_of(module, second)
                if scope is None:
                    continue
                for declaration in self.variable(module, _text(second), scope).declarations:
                    produced = _unwrap(declaration.child_by_field_name("value"))
                    if produced is not None and produced.type == "call_expression":
                        if (shape := self._initializer_source(module, function, produced)) is not None:
                            return shape
        return None

    def initializer_members(self, module: Module, function: Node, receiver: int) -> dict[str, Any]:
        """The objects installed on the callback parameter that the factory passes its result into."""
        fields: dict[str, list[Any]] = defaultdict(list)
        for symbol, writes in module.installations.items():
            for write in writes:
                if write.scope != function.start_byte or not write.objects or write.objects[0][0] != 1:
                    continue
                root = module.tree.root_node.descendant_for_byte_range(write.root, write.root + 1)
                if root is None or self.parameter_slot(module, function, root) != receiver:
                    continue
                flow = self.flow(module, _text(root), function)
                if flow is not None and flow.at(root) != frozenset({Held("own")}):
                    continue
                members = self.member_writes(module)
                for index, position in write.objects:
                    value = ("obj", (module.path, position), {})
                    if index == 1:
                        fields[write.keys[0]].append(value)
                        if not write.direct:
                            fields[write.keys[0]].append(_UNKNOWN)
                    if index == len(write.keys) - 1:
                        key = ("object", module.path, position, write.keys[-1])
                        if symbol not in members.setdefault(key, []):
                            members[key].append(symbol)
                    elif (next_pos := dict(write.objects).get(index + 1)) is not None:
                        key = ("object", module.path, position, write.keys[index])
                        module.installed_objects.setdefault(key, {})[next_pos] = True
        return {name: _agreed(choices) for name, choices in fields.items()}

    def installed_object(self, type_: Any, name: str) -> Any:
        if (identity := self.member_identity(type_)) is None:
            return None
        path = identity[1] if identity[0] == "object" else str(identity[1]).rsplit(":", 2)[0]
        module = self.modules.get(path)
        choices = None
        if module is not None and not module.typed and module.installations:
            self.member_writes(module)
            choices = module.installed_objects.get((*identity, name))
        if not choices or module is None:
            return self.installed_object(type_[:3], name) if _instance_sites(type_) else None
        values = [("obj", (module.path, literal), {}) for literal in choices]
        return _agreed(values + ([_UNKNOWN] if not all(choices.values()) else []))

    def member_writes(self, m: Module) -> dict[tuple[Any, ...], list[str]]:
        """Resolve each named installation to the value of its receiver, once per module."""
        if m.installed_members is not None:
            return m.installed_members
        out: dict[tuple[Any, ...], list[str]] = defaultdict(list)
        m.installed_members = out
        if not m.installations and b"inherits" not in m.source:
            return out
        walker = _Walker(self, m)
        for symbol, installations in m.installations.items():
            for first, keys, direct, scope_at, objects in installations:
                if not keys or not keys[-1]:
                    continue
                root = m.tree.root_node.descendant_for_byte_range(first, first + 1)
                if root is None:
                    continue
                ty = walker.standing_at(root, lambda root=root: walker.infer(root))
                if ty is None and root.type == "this":
                    function, _ = _whose_this(root)
                    if (owner := walker.symbol_of(function)) is not None:
                        ty = self.prototype_value(("held", owner))
                if ty is not None and ty[0] == "ns":
                    ty = self.commonjs_value(ty[1])
                if ty is not None and ty[0] == "one of" and len(keys) == 1:
                    # Property refinements can give several types for the same object. They still name one receiver.
                    receiver, *others = ty[1]
                    location = _object_location(receiver)
                    if location is not None and all(_object_location(option) == location for option in others):
                        ty = receiver
                if (initial := self.member_identity(ty)) is None:
                    continue
                certain = direct and (scope_at is None or root.type == "this" or self._made_in(m, initial, scope_at))
                containers = dict(objects)
                for index, key in enumerate(keys[:-1], 1):
                    if (literal := containers.get(index)) is not None and (parent := self.member_identity(ty)) is not None:
                        m.installed_objects.setdefault((*parent, key), {})[literal] = certain
                        ty = ("obj", (m.path, literal), {})
                    elif key == "prototype":
                        ty = self.prototype_value(ty)
                    else:
                        ty = walker.member_ty(ty, key)
                identity = self.member_identity(ty)
                if identity is None:
                    continue
                if not certain:
                    m.uncertain_installations.add(symbol)
                if symbol not in out[*identity, keys[-1]]:
                    out[*identity, keys[-1]].append(symbol)
                declared = self.graph.get_node(symbol)
                body = (member_body(declared) or symbol) if declared is not None else symbol
                m.installed_receivers.setdefault(body, []).append(ty)
        self._mark_other_writes(m, walker, out)
        self._inherit_installed(m, walker)
        return out

    def _mark_other_writes(self, module: Module, walker: _Walker, members: dict[tuple[Any, ...], list[str]]) -> None:
        """An ordinary write or a computed property can replace an installed function."""
        if not members:
            return
        installed = {(write.root, tuple(write.keys)) for each in module.installations.values() for write in each} | {
            (write.root, tuple(write.keys[:index]))
            for each in module.installations.values()
            for write in each
            for index, _literal in write.objects
        }
        for site in walk_syntax(module.tree.root_node, {"assignment_expression", "call_expression"}):
            if site.type == "assignment_expression":
                left = site.child_by_field_name("left")
                if left is None or left.type not in ("member_expression", "subscript_expression"):
                    continue
                root, keys = _member_path(left)
                writes = [(root, keys)]
            else:
                if self.of_library(module, site.child_by_field_name("function")) != "Object.assign":
                    continue
                args = _arguments(site)
                if len(args) < 2:
                    continue
                root, keys = _member_path(args[0])
                writes = [
                    (root, [*keys, member_key(key)])
                    for obj in args[1:]
                    if obj.type == "object"
                    for pair in obj.named_children
                    if pair.type == "pair"
                    if (key := pair.child_by_field_name("key")) is not None
                    if (value := _unwrap(pair.child_by_field_name("value"))) is not None and value.type not in _FUNCTIONS
                    if value.start_byte not in module.installed_value_offsets
                ]
            for root, keys in writes:
                if not keys or ((root.start_byte, tuple(keys)) in installed and site.type != "call_expression"):
                    continue
                if keys == ["prototype"] and site.type == "assignment_expression":
                    continue
                ty = walker.standing_at(root, lambda root=root: walker.infer(root))
                if keys[:-1] == ["prototype"]:
                    ty = self.prototype_value(ty)
                elif len(keys) != 1:
                    continue
                if (identity := self.member_identity(ty)) is None:
                    continue
                if keys[-1]:
                    module.uncertain_installations.update(members.get((*identity, keys[-1]), ()))
                else:
                    for key, symbols in members.items():
                        if key[:-1] == identity:
                            module.uncertain_installations.update(symbols)

    def _made_in(self, module: Module, identity: tuple[Any, ...], scope_at: int) -> bool:
        if identity[0] != "object" or identity[1] != module.path or not isinstance(identity[2], int):
            return False
        at = identity[2]
        made = module.tree.root_node.descendant_for_byte_range(at, at + 1)
        return made is not None and _function_around(made).start_byte == scope_at

    def certain_installation(self, symbol: str) -> bool:
        node = self.graph.get_node(symbol)
        module = self.modules.get(node.file_path) if node is not None else None
        return module is not None and symbol not in module.uncertain_installations

    def commonjs_value(self, module: Module) -> Any:
        """An object exported by CommonJS, including one returned by an immediately invoked factory."""
        if module.typed or module.has_esm or b"exports" not in module.source:
            return None
        return self.worked_out(("commonjs_value", module.path), lambda: self._commonjs_value(module))

    def _commonjs_value(self, module: Module) -> Any:
        exports = self.commonjs_exports(module)
        if values := exports.values:
            if None in values and exports.flow is not None:
                outcomes = exports.flow.whole_flow().at_last()
                if not any(held.how == "whole" and held.node is None for held in outcomes):
                    values = tuple(value for value in values if value is not None)
            flow = exports.flow
            inferred = [
                self._commonjs_whole_option(option, rewritten=flow is not None and bool(flow.local_members) and flow.local_export == given)
                for given in values
                for option in _options(self.expression_value(module, given))
            ]
            return _agreed(inferred)
        if not module.installations or b"module.exports" not in module.source:
            return None
        values = []
        for assignment in walk_syntax(module.tree.root_node, {"assignment_expression"}):
            left = assignment.child_by_field_name("left")
            if left is None or _text(left) != "module.exports":
                continue
            name = left.child_by_field_name("object")
            if name is None or self.scope_of(module, name) is not None or "module" in module.variables:
                continue
            wrapper = _function_around(assignment)
            value = _unwrap(assignment.child_by_field_name("right"))
            if value is None or value.type != "call_expression" or wrapper == module.tree.root_node:
                continue
            call = wrapper.parent
            while call is not None and call.type == "parenthesized_expression":
                call = call.parent
            if call is None or call.type != "call_expression" or _unwrap(call.child_by_field_name("function")) != wrapper:
                continue
            factory = _unwrap(value.child_by_field_name("function"))
            if factory is None or factory.type != "identifier" or self.scope_of(module, factory) != wrapper:
                continue
            for parameter, actual in zip(_all_parameters(wrapper), _arguments(call), strict=False):
                named = parameter.child_by_field_name("pattern") or parameter
                if _text(named) == _text(factory) and (actual := _unwrap(actual)) is not None and actual.type in _FUNCTIONS:
                    values.append(self.inferred(module, actual))
        return _agreed(values) if values else None

    def object_literal(self, value: Any) -> tuple[Module, Node] | None:
        location = _object_location(value)
        if location is None or not isinstance(location[1], int) or (module := self.module(location[0])) is None:
            return None
        node = module.tree.root_node.descendant_for_byte_range(location[1], location[1] + 1)
        if node is not None and node.type != "object":
            node = node.parent
        return (module, node) if node is not None and node.type == "object" else None

    def block_function_bindings(self, module: Module) -> set[tuple[Node | None, str]]:
        if module.typed or b"function" not in module.source:
            return set()
        return self.worked_out(
            ("block function bindings", module.path),
            lambda: {
                binding
                for declaration in walk_syntax(module.tree.root_node, {"function_declaration"})
                if (binding := block_function_binding(declaration, lambda scope: self.bound_in(module, scope).keys())) is not None
            },
        )

    def _commonjs_whole_option(self, value: Any, *, rewritten: bool) -> Any:
        if value is not None and value[0] == "ns":
            return self.commonjs_value(value[1]) if len(value) > 2 and not rewritten else None
        return self._commonjs_object_value(value)

    def _commonjs_object_value(self, value: Any) -> Any:
        """Take only the values the export lookup can follow."""
        if not isinstance(value, tuple):
            return value
        if value[0] in ("class", "static") and self._class_binding_changed(value[1]):
            return None
        if value[0] == "obj":
            unknown = {}
            if (declared := self.object_literal(value)) is not None and (bindings := self.block_function_bindings(declared[0])):
                unknown = self.object_members(*declared, block_bindings=bindings)
            members = {key: self._commonjs_object_value(item) for key, item in value[2].items() if unknown.get(key) is not _UNKNOWN}
            return (*value[:2], members, *value[3:])
        if value[0] == "one of":
            return _agreed([self._commonjs_object_value(option) for option in value[1]])
        return value

    def _class_binding_changed(self, klass: ClassInfo, *, include_direct: bool = True, known_only: bool = False) -> bool:
        """Check bindings behind the legacy class lookup without inferring a replacement."""
        origin = klass
        seen: set[ClassInfo] = set()
        while klass not in seen:
            seen.add(klass)
            module, heritage = klass.module, klass.heritage
            declaration = (klass.whose or klass).declaration
            if declaration is not None:
                binding = declaration.child_by_field_name("name")
                parent = declaration.parent
                if declaration.type == "class" and parent is not None and parent.type == "variable_declarator":
                    binding = parent.child_by_field_name("name")
                if (
                    not known_only
                    and (include_direct or klass is not origin)
                    and _text(binding) in module.assigned
                    and self.scope_of(module, binding) is None
                ):
                    return True
            if heritage is None:
                break
            for ref in walk_syntax(heritage, {"identifier"}):
                name = _text(ref)
                if name in module.classes and (name in module.assigned or self.scope_of(module, ref) is not None):
                    if not known_only:
                        return True
                    flow = self.flow(module, name, module.tree.root_node) if self.scope_of(module, ref) is None else None
                    if flow is not None and any(
                        held.how == "set"
                        and (value := _unwrap(held.node)) is not None
                        and (
                            value.type == "class"
                            or (value.type == "identifier" and _text(value) != name and _text(value) in module.classes)
                        )
                        for held in flow.at(ref) or ()
                    ):
                        return True
            base = klass.above or self.class_named(module, heritage)
            if base is None:
                break
            klass = base
        return False

    def _inherit_installed(self, module: Module, walker: _Walker) -> None:
        """``util.inherits(Child, Parent)`` installs the same instance methods that the parent value has."""
        if b"inherits" not in module.source:
            return
        for call in walk_syntax(module.tree.root_node, {"call_expression"}):
            fn = _unwrap(call.child_by_field_name("function"))
            if fn is None or fn.type != "member_expression" or _text(fn.child_by_field_name("property")) != "inherits":
                continue
            obj = _unwrap(fn.child_by_field_name("object"))
            if obj is None or obj.type != "identifier" or self.scope_of(module, obj) is not None:
                continue
            spec, name = module.imports.get(_text(obj), ("", ""))
            if spec not in ("util", "node:util") or name not in ("*", "default") or _text(obj) in module.assigned:
                continue
            args = _arguments(call)
            scope, direct = _installation_scope(call)
            if len(args) != 2 or not direct or scope.type != "program":
                continue
            child, parent = (self.prototype_value(walker.standing_at(arg, lambda arg=arg: walker.infer(arg))) for arg in args)
            if (identity := self.member_identity(child)) is not None and parent is not None:
                previous = module.installed_bases.get(identity)
                module.installed_bases[identity] = _agreed([previous, parent]) if previous is not None else parent

    def outside_name(self, m: Module, ref: Any, is_local: bool) -> dict[str, str]:
        """What a type or value that is none of the project's is called: its ``name``, with the ``package`` that exports it under this name,
        however the file calls it; the name alone for one of the language's own; ``unknown`` for what cannot be followed, ``mixin(Base)``."""
        written = " ".join(m.source[ref.start_byte : ref.end_byte].decode("utf-8", errors="replace").split())
        if ref.type not in _NAMES or is_local:
            return {"unknown": written}
        first, *more = _parts(ref)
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

    def signatures_of(self, m: Module, ann: Any) -> tuple[Module, list[Any]] | None:
        """The return annotations of a function type, and the module they are written in; None for any other type.
        Follows aliases, interfaces with call signatures, ``typeof f`` and unions (``(() => void) | undefined``)."""
        found = [s for at, end, _ in _Ends(self, [(m, ann, None)]).found if (s := self._signatures_in(at, end)) is not None]
        return found[0] if len(found) == 1 else (m, []) if found else None

    def _signatures_in(self, m: Module, end: Any) -> tuple[Module, list[Any]] | None:
        if end is not None and (end.type in _TYPE_NAMES or end.type == "generic_type"):
            ref = end.child_by_field_name("name") if end.type == "generic_type" else end
            b = self.bind_reference(m, ref) if not self.is_shadowed(ref) else None
            if b is None:
                return (m, []) if self.is_builtin(m, ref) and _text(ref) == "Function" else None
            m, end = b[1], b[1].types.get(b[2])
        if end is None:
            return None
        if end.type == "function_type" or end.type in _METHOD_SIGNATURES:
            return m, [end.child_by_field_name("return_type")]
        if end.type in ("object_type", "interface_body"):
            calls = [c.child_by_field_name("return_type") for c in end.named_children if c.type == "call_signature"]
            return (m, calls) if calls else None
        if end.type == "type_query":
            b = self.queried(m, end)
            return (b[1], [b[1].returns.get(b[2])]) if b is not None and self._decl_node(b[1], b[2]) is not None else None
        return None

    def ty_from_annotation(self, m: Module, ann: Any) -> Any:
        """The type that an annotation in module ``m`` names."""
        if ann is None:
            return self._ty_of([(m, ann, None)])
        key = (m.path, ann.start_byte, ann.end_byte, ann.type)
        return self._remembered(self._annotated, key, lambda: self._ty_of([(m, ann, None)]))

    def _remembered(self, held: dict[Any, Any], key: Any, compute: Callable[[], Any]) -> Any:
        """What *compute* finds, found once. Not kept where it hangs on a value that is being worked out just now (`worked_out`)."""
        if key in held:
            return held[key]
        before, self._low = self._low, len(self._in_hand) + 1
        found = compute()
        if self._low > len(self._in_hand):
            held[key] = found
        self._low = min(before, self._low)
        return found

    def ty_inside(self, c: ClassInfo, m: Module, ann: Any) -> Any:
        """The type of an annotation of a member of a type, with what stands there for the type parameters around it."""
        stands = c.stands_in(ann) if c.stands else {}
        return self.ty_in_call(m, ann, stands) if stands else self.ty_from_annotation(m, ann)

    def ty_in_call(self, m: Module, ann: Any, stands: dict[str, Any]) -> Any:
        """The type of an annotation of a signature, with what a call gives its type parameters."""
        return self._ty_of([(m, ann, _known(m, stands))])

    def _ty_of(self, types: list[_Type], around: frozenset[tuple[str, int]] = frozenset(), again: int = 0, names: int = 0) -> Any:
        """The type of a value that has one of these types. *around*: where the types are written that hold it, as the ``Tree`` of
        ``type Tree = Leaf | Tree[]``; *again*: how often such a place came back, for this one goes on without an end; *names*: how
        many of the types that hold it were read through a name."""
        ends = _Ends(self, types, left=frozenset({"Pick", "Omit"}) if self._described_members else frozenset())
        names += bool(ends.entered)
        found: list[Any] = []
        held: dict[str, list[_Type]] = defaultdict(list)
        unread: set[tuple[Any, ...]] = set()

        def inside_type(parts: list[_Type]) -> Any:
            places = frozenset((module.path, inner.start_byte) for module, inner, _ in parts if inner is not None)
            opened = again + (places <= around)
            return self._ty_of(parts, around | places, opened, names) if opened < _MAX_AGAIN and names <= _MAX_HELD else None

        for m, end, given in ends.found:
            how, inner = self.holds(m, end)
            if how == "map" and (index := self.map_key(m, end)) is not None:
                found.append(("map", inside_type([(m, inner, given)]), inside_type([(m, index, given)])))
            elif how:
                held[how].append((m, inner, given))
            elif end is not None and end.type == "tuple_type":
                parts = []
                for part in end.named_children:
                    if part.type == "comment":
                        continue
                    inner = part.child_by_field_name("type") or part
                    if part.type == "rest_type" or inner.type == "rest_type" or _is_rest(part):
                        parts.append(_UNKNOWN)
                        break
                    parts.append(inside_type([(m, inner, given)]))
                found.append(("tuple", tuple(parts)))
            else:
                found.append(self._end_ty(m, end, given))
                if found[-1] is None:
                    unread.add(self.unread(m, end))
        for how, inside in held.items():
            ty = inside_type(inside)
            if how == "awaited":
                found += (awaited := _awaited(ty))
                unread |= {_UNKNOWN} if None in awaited else set()
            else:
                found.append((how, ty) if ty else None)
                unread |= set() if ty else {_FAR}
        if None not in found or _agreed(found) in (None, _NOTHING):
            return _agreed(found)
        return _agreed([ty for ty in found if ty is not None] + sorted(unread))

    def unread(self, m: Module, end: Any) -> tuple[Any, ...]:
        """What is known of an end of a type that says no class of the project: whether a value of it can be an instance of one."""
        if end is None:
            return _UNKNOWN
        if end.type == "predefined_type":
            return _ANYTHING if _text(end) in ("any", "unknown") else _NO_CLASS
        if end.type in ("literal_type", "template_literal_type", "function_type", "constructor_type"):
            return _NO_CLASS
        if end.type in ("array_type", "tuple_type"):
            return _FAR
        name = end.child_by_field_name("name") if end.type == "generic_type" else end if end.type in _TYPE_NAMES else None
        if name is None:
            return _UNKNOWN
        bound = self.bind_module_name(m, _parts(name)[0])
        is_far = bound is not None and bound[0] == "package"
        return _FAR if is_far or (end is name and self.is_builtin(m, name)) else _UNKNOWN

    def library_type(self, m: Module, ann: Any) -> tuple[str, list[Any]]:
        """The name and the arguments of ``Map<K, V>`` and any other generic type of the language; no name for one of the project."""
        base = ann.child_by_field_name("name")
        return _text(base).removeprefix("globalThis.") if self.is_builtin(m, base) else "", _type_arguments(ann)

    def map_key(self, m: Module, ann: Any) -> Any:
        """Only these built-ins iterate entries. A Record or a WeakMap has no iterator."""
        name, args = self.library_type(m, ann)
        return args[0] if name in ("Map", "ReadonlyMap") and len(args) == 2 else None

    def holds(self, m: Module, end: Any) -> tuple[str, Any]:
        """What a value of a type gives its elements, its values or its result from, and the type of these."""
        if end is None or end.type not in ("array_type", "generic_type"):
            return "", None
        if end.type == "array_type":
            return "elem", next(iter(end.named_children), None)
        name, args = self.library_type(m, end)
        if not args:
            return "", None
        if name in builtin.MAPS or name == "Record":
            return "map", args[-1]
        how = "elem" if name in builtin.ITERABLES else "promise" if name in builtin.PROMISES else "awaited" if name == "Awaited" else ""
        return how, args[0]

    def declared_inside(self, m: Module, ann: Any, name: str | None, element: Any = None) -> tuple[Module, Any] | None:
        """The type that is written for a member of an object with this type, by its name or for all of them, or (without a name) for this
        *element* of a list. Only a tuple asks where it stands: a list may have ten thousand, and each would look through all before it."""
        ends = _Ends(self, [(m, ann, None)]).found
        if len(ends) != 1 or ends[0][1] is None:
            return None  # of several types, which one it is can hang on another member
        at, end, _ = ends[0]
        how, inner = self.holds(at, end)
        if name is None:
            if end.type == "tuple_type":
                parts = [c for c in end.named_children if c.type != "comment"]
                position = _position(element, len(parts))
                part = parts[position] if position is not None else None
                return (at, part.child_by_field_name("type") or part) if part is not None and part.type != "rest_type" else None
            return (at, inner) if how == "elem" else None
        if how == "map":
            return at, inner
        ty = self._end_ty(at, end) if not how else None
        # Instantiations can differ while every one declares this member at the same place.
        options = iter(_options(ty))
        first = self._declared_member_type(next(options), name)
        return first if first is not None and all(self._declared_member_type(option, name) == first for option in options) else None

    def _declared_member_type(self, ty: Any, name: str) -> tuple[Module, Any] | None:
        if ty[0] != "class":
            return None
        for c in self._chain(ty[1], name):
            if (member := c.typed.get(name)) is not None:
                return c.module, member if member.type in _METHOD_SIGNATURES else member.child_by_field_name("type")
        ways = self._ways(ty[1], name) if name else []  # ``table[key]`` has no name
        if ways or (ways is None and ty[1].joined):  # several parts of ``A & B`` have it, or one may; what an interface has fits its index signature
            return None
        return next(((c.module, c.entries) for c in self._chain(ty[1], "") if c.entries is not None), None)

    def entry_ty(self, ty: Any) -> Any:
        """The type of ``table[name]``: that of the elements or values, or the one that an object type gives all its members."""
        if ty is None or ty[0] != "class":
            return ty[1] if ty and ty[0] in ("elem", "map") else None
        return next((self.ty_from_annotation(c.module, c.entries) for c in self._chain(ty[1], "") if c.entries is not None), None)

    def same_name(self, m: Module, name: Any, at: Module, other: Any) -> bool:
        """Whether a name of a type in one module and one in another mean the same declaration, or the same type of the language."""
        one, two = (
            self.bind_module_name(module, _text(ref)) if ref.type == "type_identifier" else self.bind_reference(module, ref)
            for module, ref in ((m, name), (at, other))
        )
        if one is None or two is None:
            return one is two and _text(name) == _text(other)
        return _ident(one) == _ident(two)

    def _end_ty(self, m: Module, end: Any, given: _Given | None = None) -> Any:
        """The type of one of the ends of ``_Ends`` that holds no other one."""
        if end is None or isinstance(end, _Known):
            return end.ty if end is not None else None
        if end.type in ("object_type", "intersection_type"):
            return ("class", self.shape_in_place(m, end, given))
        if end.type == "constructor_type":  # ``new (...args: any[]) => Shop`` is what makes one: the class itself, or one built on it
            made = self._ty_of([(m, end.child_by_field_name("type"), given)])
            return ("static", made[1]) if made is not None and made[0] == "class" and not made[1].shape else None
        if end.type == "type_query":
            if (ref := self.queried_here(m, end)) is not None:
                return _like(self.worked_out((m.path, end.start_byte, "typeof"), lambda: _Walker(self, m).infer_there(ref)))
            b = self.queried(m, end)
            if (description := self.described_type(b, m, end)) is not None:
                return _agreed([("class", description), None])
            written = b[1].variables.get(b[2], (None, None))[0] if b is not None and b[0] == "local" else None
            if b is None or written is None:
                return _like(self.value_ty(b))
            # ``const fetch: typeof fetch``: TypeScript refuses it, and it may stand there
            return self.worked_out((b[1].path, f"typeof:{written.start_byte}"), lambda: self.ty_from_annotation(b[1], written))
        if end.type == "lookup_type" and self._described_members:
            parts = [child for child in end.named_children if child.type != "comment"]
            if len(parts) == 2:
                queried, key = _plain_type(parts[0]), parts[1]
                literal = key.named_children[0] if key.type == "literal_type" and key.named_children else None
                if queried is not None and queried.type == "type_query" and literal is not None and (name := _fixed_text(literal)) is not None:
                    described = self._description(self.queried(m, queried))
                    if described is not None and name not in described.fields:
                        return _agreed([("class", described), None])
        if end.type == "generic_type":
            name, args = self.library_type(m, end)
            if not name and len(args) == 1 and args[0].type == "type_query":
                ref = end.child_by_field_name("name")
                origin = self.bind_module_name(m, _parts(ref)[0]) if ref is not None and not self.is_shadowed(ref) else None
                if origin is not None and origin[0] == "package" and (description := self.described_type(self.queried(m, args[0]), m, args[0])):
                    return _agreed([("class", description), None])
            if name in ("Pick", "Omit") and args:
                return self.worked_out(
                    (*_place((m, end, given)), "described copy"),
                    lambda: self._copy_described(m, end, args[0], given),
                )
            if name == "InstanceType" and args:
                b = self.queried(m, args[0]) if args[0].type == "type_query" else None
                held = self.held_by(b) if b is not None else None
                c = held[1].classes.get(held[2]) if held is not None else None
                return ("class", c) if c is not None else None
            if name == "ReturnType" and args:
                return self.worked_out((m.path, args[0].start_byte, name), lambda: self._returned_by(m, args[0]))
        elif end.type not in _TYPE_NAMES:
            return None
        ref = end.child_by_field_name("name") if end.type == "generic_type" else end
        c = self.class_named(m, ref) if not self.is_shadowed(ref) else None
        if c is None:
            return None
        return ("class", self.with_defaults(c) if end is ref else self.with_arguments(c, m, end, given) if c.joined else c)

    def _copy_described(self, m: Module, whole: Node, base: Node, given: _Given | None) -> tuple | None:
        """Keep the written selection when a type copies the fields of a described object."""
        ty = self._ty_of([(m, base, given)])
        if any(o[0] == "class" and self.has_described_fields(o[1]) for o in _options(ty)):
            return ("class", self.shape_in_place(m, whole, given))
        return ty

    def has_described_fields(self, info: ClassInfo) -> bool:
        """Whether a known part of this type carries the field names of a described object."""
        if not self._described_members:
            return False
        return info.described or bool(info.parts and self.worked_out(
            (info, "described fields"),
            lambda: any(
                ty[0] == "class" and self.has_described_fields(ty[1])
                for part in info.parts
                for _, types, _ in self._ends_of_part(info, part)
                for ty in types
            ),
        ))

    def described_type(self, binding: tuple | None, m: Module, query: Node) -> ClassInfo | None:
        """A type query can carry the described keys of the named value or of an opaque projection of it."""
        if binding is None and self.queried_here(m, query) is None:
            projection = next(iter(query.named_children), None)
            if projection is None or projection.type != "member_expression":
                return None
            binding = self.bind_reference(m, projection.child_by_field_name("object"))
            if binding is not None and (known := self._description(binding)) is not None:
                return known if _text(projection.child_by_field_name("property")) not in known.fields else None
        return self._description(binding)

    def _description(self, binding: tuple | None, *, include_external_literal: bool = False) -> ClassInfo | None:
        if binding is None or binding[0] != "local":
            return None
        _, module, name = binding
        written = module.variables.get(name, (None, None))[0]
        if written is not None:
            return None
        owner_id = module.decls.get(name, "")
        info = module.descriptions.get(owner_id)
        if info is not None:
            return info if include_external_literal or not info.external_literal else None
        owner = self.graph.get_node(owner_id) if include_external_literal else None
        if owner is None or not (owner.metadata or {}).get(EXTERNAL_LITERAL_KEYS):
            return None
        info = module.descriptions[owner_id] = ClassInfo(module, "", None, shape=True, external_literal=True)
        for member in external_literal_symbols(owner, module.tree, module.source):
            info.fields[member.name] = ("", None)
            info.declared[member.name, False] = member.id
            self._external_fields[member.id] = member
        return info

    def with_arguments(self, c: ClassInfo, m: Module, end: Any, given: _Given | None) -> ClassInfo:
        """``A & B`` by its name, with what is written there for its parameters: ``Ordered<Box>`` of ``type Ordered<T> = T & { index: string }``.
        The same types make the same one again; of a type that is written with itself, and inside many others, nothing is known of them."""
        declaration = c.declaration
        declared = declaration.child_by_field_name("type_parameters") if declaration is not None else None
        parameters = [p for p in declared.named_children if p.type != "comment"] if declared is not None else []
        if declaration is None or not parameters:
            return c
        place = (m.path, end.start_byte, "with arguments")
        is_plain = given is None or given.names.keys().isdisjoint(_names_in(end))  # it names nothing of what is given: the same type each time
        if is_plain and place in self._applied:
            return self._applied[place]
        if place in self._in_hand:  # as in `worked_out`
            self._low = min(self._low, self._in_hand[place])
            return c
        at, before = len(self._in_hand), self._low
        self._in_hand[place], self._low = at, at + 1
        is_first = not any(key[-1] == "with arguments" for key in self._in_hand if key != place)
        inside = _Given({_text(p.child_by_field_name("name")): _Stands() for p in parameters})
        stands: dict[str, tuple[Any, Any]] = {}
        for parameter, ty in zip(parameters, self.arguments(m, end, given, c.module, parameters, inside), strict=True):
            name = _text(parameter.child_by_field_name("name"))
            self.put_in(inside.names[name], ty)
            stands[name] = parameter, self._as_argument(ty)
        del self._in_hand[place]
        needs_itself, self._low = self._low <= at, min(before, self._low)
        if is_first:
            self._arguments_now.clear()
        if needs_itself:
            return c
        depth = 1 + max(_depth(ty) for _, ty in stands.values())
        if depth > _MAX_HELD:
            stands, depth = {name: (parameter, None) for name, (parameter, _) in stands.items()}, 1
        key = (
            c.module.path,
            declaration.start_byte,
            *((name, _as_key(ty)) for name, (_, ty) in sorted(stands.items(), key=lambda each: each[0])),
        )
        if key not in self._shapes:
            self._shapes[key] = replace(c, stands=stands, depth=depth, ways={})
        if is_plain and is_first:
            self._applied[place] = self._shapes[key]
        return self._shapes[key]

    def put_in(self, stands: _Stands, ty: _Type) -> bool:
        """Lets a type stand for a type parameter, too; whether it is a new one."""
        if (place := _place(ty)) in stands.types:
            return False
        stands.types[place] = ty
        if ty[2] is not None:
            self.stand_in_types.add(stands)
        return True

    def _as_argument(self, ty: _Type) -> Any:
        """The type that is written for a parameter of ``A & B``. ``Omit<Box, "size">`` stays one that leaves something out, and ``"size" | "id"`` names
        that are asked for. Found once for each type that stands for the names in it: of ``Pair<Pair<A>>`` each level asks twice for the one below."""
        m, node, given = ty
        if node is None or isinstance(node, _Known):
            return self._ty_of([ty])
        around = given.names if given is not None else {}
        stands = dict[str, Any]()
        for name in _names_in(node) & around.keys():
            place, each = next(iter(around[name].types.items()), ((), None))
            if each is None or len(around[name].types) != 1:
                stands[name] = None
            elif isinstance(each[1], _Known):  # its place says the name alone, which the ``T`` of another type has, too
                stands[name] = self._as_argument(each)
            else:
                if place not in self._arguments_now:
                    self._arguments_now[place] = None  # ``<T = U, U = T>``
                    self._arguments_now[place] = self._as_argument(each)
                stands[name] = self._arguments_now[place]
        key = (m.path, node.start_byte, node.end_byte, *((name, _as_key(held)) for name, held in sorted(stands.items(), key=lambda each: each[0])))
        return self._remembered(self._arguments, key, lambda: self._read_argument((m, node, _known(m, stands) if stands else None)))

    def _read_argument(self, ty: _Type) -> Any:
        names = set[str | None]()
        for _, end, _ in _Ends(self, [ty]).found:
            if isinstance(end, _Known):
                names |= {*end.ty[2], *end.ty[3]} if end.ty is not None and end.ty[:2] == _NAMES_ASKED else {None}
            else:
                names.add(_fixed_text(end.named_children[0]) if end is not None and end.type == "literal_type" else None)
        if names and None not in names:
            has = {name: self.has_key(ty, name) for name in sorted(name for name in names if name is not None)}
            return (*_NAMES_ASKED, *(tuple(name for name, answer in has.items() if answer is asked) for asked in (True, None)))
        if any(without for without, *_ in self._ends_apart(ty)):
            return ("class", self.shape_in_place(*ty))
        return self._ty_of([ty])

    def with_defaults(self, c: ClassInfo) -> ClassInfo:
        """A class or interface that is named without arguments: ``Read`` of ``interface Read<T = any> { data: T }`` holds ``any``."""
        if c not in self._with_defaults:
            self._with_defaults[c] = c  # for a default that names the type itself
            decl = c.declaration.child_by_field_name("type_parameters") if c.declaration is not None else None
            given = [(p, d) for p in (decl.named_children if decl is not None else ()) if (d := p.child_by_field_name("value")) is not None]
            stands = {_text(p.child_by_field_name("name")): (p, self._as_argument((c.module, d.named_children[0], None))) for p, d in given}
            if stands:
                self._with_defaults[c] = replace(c, stands=stands, depth=1, ways={})
        return self._with_defaults[c]

    def queried_here(self, m: Module, query: Any) -> Any:
        """What ``typeof x`` names where a function or block around it declares ``x``; None where that is the file's, or nobody's."""
        ref = name = next(iter(query.named_children), None)
        while name is not None and name.type in ("member_expression", "instantiation_expression"):
            name = name.child_by_field_name("object" if name.type == "member_expression" else "function")
        return ref if name is not None and name.type == "identifier" and self.scope_of(m, name) is not None else None

    def queried(self, m: Module, query: Any) -> tuple | None:
        """The module-level declaration that ``typeof x`` names."""
        ref = next(iter(query.named_children), None) if self.queried_here(m, query) is None else None
        return self.bind_reference(m, ref.child_by_field_name("function") if ref is not None and ref.type == "instantiation_expression" else ref)

    def _returned_by(self, m: Module, function: Any) -> Any:
        """``ReturnType`` of a type."""
        if function.type == "type_query" and function.named_children:
            b = self.queried(m, function)
            at, last = next(reversed(self.functions_named(b)), (m, None))  # of overloads, TypeScript takes the last one
        else:
            each = [next(reversed(self.functions_of([(at, end)])), (m, None)) for at, end, _ in _Ends(self, [(m, function, None)]).found]
            return _agreed([self.given_back(at, f) for at, f in each])  # of ``A | B`` one of each
        return self.given_back(at, last) if last is not None else self.return_ty(b, [])

    def given_back(self, m: Module, function: Any) -> Any:
        """What a function returns, whatever it has to be given."""
        if function is None:
            return None
        written = function.child_by_field_name("return_type")
        return self.ty_from_annotation(m, written) if written is not None or function.child_by_field_name("body") is None else self.inferred(m, function)

    def functions_of(self, types: list[tuple[Module, Any]], depth: int = 0) -> list[tuple[Module, Node | None]]:
        """Every function type the given types can be: through aliases, unions, intersections, interfaces with call
        signatures and the constraint of a signature's own type parameter. ``(module, None)`` stands for a type that may
        be a function and cannot be read here, so whoever asks for agreement gets none."""
        found: list[tuple[Module, Node | None]] = []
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

    def _functions_of(self, m: Module, ann: Any, depth: int) -> list[tuple[Module, Node | None]]:
        t = ann.type
        if t in ("function_type", "function_signature") or t in _METHOD_SIGNATURES:
            return [(m, ann)]
        if t in ("type_annotation", "parenthesized_type", "readonly_type", "union_type", "intersection_type", "constraint"):
            return self.functions_of([(m, c) for c in ann.named_children if c.type != "comment"], depth + 1)
        if t == "conditional_type":
            return self.functions_of([(m, c) for c in _both_ends(ann)], depth + 1)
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
        if t == "intersection_type":
            parts = [self.takes_void(m, c, depth + 1) for c in ann.named_children if c.type != "comment"]
            return False if False in parts else None if None in parts else True
        if t == "predefined_type":
            return _text(ann) == "void"
        if t == "type_identifier" and (parameter := _type_parameter(ann)) is not None:
            constraint = parameter.child_by_field_name("constraint")
            return self.takes_void(m, constraint, depth + 1) if constraint is not None else None
        if t == "type_identifier" and not self.is_shadowed(ann):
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
        if t == "function_type":
            return kind == "function" and _asks_for_no_more(arg, ann)
        if t == "template_literal_type":
            return None if kind == "string" else False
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
    @lru_cache(maxsize=_MAX_KEPT)
    def is_shadowed(ref: Any) -> bool:
        """Whether a type name means a class or type declared in a block around it, not one of the module."""
        name, node = _parts(ref)[0], ref.parent
        while node is not None:
            if node.type in ("statement_block", "switch_body") and name in _types_declared_in(node):
                return True
            node = node.parent
        return False

    def functions_named(self, b: tuple | None, depth: int = 0) -> list[tuple[Module, Node | None]]:
        """The declarations of a module-level function, or of what a variable holds."""
        if b is None or depth > 8:
            return []
        if b[0] == "cjs":
            _, module, name, *property_ = b
            values = self.commonjs_exports(module).values if name == "default" and not property_ else (self._commonjs_member(module, name),)
            found = []
            for value in values:
                if value is not None and value.type in _FUNCTIONS:
                    found.append((module, value))
                elif value is not None and value.type in _READS and _text(value) not in module.assigned:
                    found.extend(self.functions_named(self.bind_module_name(module, _text(value)), depth + 1))
            return found
        if b[0] != "local":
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
        binding itself. A later assignment makes the name its own. A declared type does so for a class only: a call runs
        the function that a name holds, whatever type is written on it."""
        seen, at, typed = set(), b, False
        while at is not None and at[0] == "local" and (at[1].path, at[2]) not in seen:
            _, m, name = at
            if name in m.functions or name in m.classes:
                return b if typed and name not in m.functions else at
            seen.add((m.path, name))
            ann, value = m.variables.get(name, (None, None))
            typed = typed or ann is not None or (value is not None and _cast_type(value) is not None)
            if value is None or name in m.assigned:
                break
            at = self.bind_reference(m, _unwrap(value))
        return b

    @staticmethod
    def has_own_type(b: tuple) -> bool:
        """Whether a constant that holds a function is a thing of its own, by the type written on it, ``const send: Send = post as Send``, or
        because a call made it, ``const later = throttle(send)``: that is what a call of it names, and the function is what runs."""
        ann, value = b[1].variables.get(b[2], (None, None))
        made = _unwrap(value)
        is_made = made is not None and made.type == "call_expression" and not _is_require(made)
        return ann is not None or is_made or (value is not None and _cast_type(value) is not None)

    def base_of(self, c: ClassInfo) -> ClassInfo | None:
        base = c.above
        if base is None and c.heritage is not None:
            base = self.class_named(c.module, c.heritage) or self._made_base(c)
        return base.itself if base is not None and c.whose is not None else base

    def _made_base(self, c: ClassInfo) -> ClassInfo | None:
        """The class of any other expression behind ``extends``: ``extends walks(Animal)``, or a name for what that gave."""
        if c.shape or c.heritage.type not in _GIVES_A_CLASS:
            return None
        ty = self.whole_of(self.worked_out((c.module.path, c.heritage.start_byte, "base"), lambda: _Walker(self, c.module).infer_there(c.heritage)))
        return ty[1] if ty is not None and ty[0] == "static" else None

    @staticmethod
    def base_parameter(c: ClassInfo) -> int | None:
        """Which parameter of the function around it a class extends: 0 for ``(Base) => class extends Base {}``."""
        if c.above is not None or c.heritage is None or c.heritage.type != "identifier" or c.declaration is None:
            return None
        if _function_around(c.declaration).type not in _FUNCTIONS:
            return None
        given = [_text(p.child_by_field_name("pattern") or p) for p in _parameters(_function_around(c.declaration))]
        return given.index(_text(c.heritage)) if _text(c.heritage) in given else None

    def bases_asked(self, m: Module) -> dict[str, set[int]]:
        """The functions of a file that give back or hold a class which extends one of their parameters, and which one."""
        if m.path not in self._bases_asked:
            found = self._bases_asked[m.path] = defaultdict(set)
            if m.class_values or any(node_id.endswith(f":{NodeKind.CLASS}") for node_id in m.nested.values()):
                walker = _Walker(self, m)
                for decl in self.nodes_of_classes(m).values():
                    info = decl if isinstance(decl, ClassInfo) else self.class_info(m, decl)
                    index = self.base_parameter(info) if info is not None else None
                    if info is not None and index is not None and (function := walker.symbol_of(_function_around(info.declaration))) is not None:
                        found[function].add(index)
        return self._bases_asked[m.path]

    def on_base(self, c: ClassInfo, base: ClassInfo) -> ClassInfo:
        """The class that a function gives back where it is given *base* to extend."""
        if (c, base) not in self._on_base:
            made = self._on_base[c, base] = replace(c, above=base, ways={})
            made.itself = replace(c.itself, above=base, ways={}, whose=made) if c.itself is not None else None
        return self._on_base[c, base]

    def _chain(self, c: ClassInfo, name: str) -> Iterator[ClassInfo]:
        """The types in which a member of *c* called *name* is looked for, in order: its own and its bases'. None of the
        parts of ``A & B`` when several have it, or one is not known."""
        at, seen = c, frozenset[ClassInfo]()
        while at is not None and at not in seen and len(seen) < _MAX_CHAIN:
            if at.joined or at.parts:
                ways = self._ways(at, name, seen)
                yield from ways[0] if ways and _is_one(ways, name) else ()
                return
            seen |= {at}
            yield at
            at = self.base_of(at)

    def _ways(self, c: ClassInfo, name: str, seen: frozenset[ClassInfo] = frozenset(), known: bool = False) -> list[list[ClassInfo]] | None:
        """`_ways_from`, found once for each type and name."""
        if seen:
            return self._ways_from(c, name, seen, known)
        return self._remembered(c.ways, (name, known), lambda: self._ways_from(c, name, seen, known))

    def _ways_from(self, c: ClassInfo, name: str, seen: frozenset[ClassInfo], known: bool) -> list[list[ClassInfo]] | None:
        """The types from *c* to each one that declares the member: several where parts of ``A & B`` do, at any depth. Empty
        when none does; None when a type that may have it is not known, or with *known* only what the known ones say."""
        line: list[ClassInfo] = []
        at: ClassInfo | None = c
        while at is not None and at not in seen:
            if len(seen) >= _MAX_CHAIN:
                return [] if known else None
            seen |= {at}
            if not at.joined:
                line.append(at)
                if at.declares(name):
                    return [line]
            if at.joined or at.parts:
                ways = self._parts_with(at, name, seen, known)
                return None if ways is None else [line + way for way in ways]
            if at.heritage is not None and self.base_of(at) is None:
                return [] if known else None
            at = self.base_of(at)
        return []

    def _parts_with(self, c: ClassInfo, name: str, seen: frozenset[ClassInfo], known: bool) -> list[list[ClassInfo]] | None:
        """``_ways`` through the parts of ``A & B``, or through the first of several bases that has the member."""
        found = [[c]] if c.joined and c.declares(name) else []
        for is_sure, options in self._parts_for(c, name):
            ways: list[list[ClassInfo]] = []
            for ty in (option for option in options if option != _LEFT_OUT):
                more = self._ways(ty[1], name, seen, known) if ty[0] == "class" else [] if known else None
                if more is None:
                    return None
                ways += more
            if ways and not c.joined and is_sure:
                return found + ways
            found += [way for way in ways if all(way[-1] is not other[-1] for other in found)]
        return found

    def _parts_for(self, c: ClassInfo, name: str) -> Iterator[tuple[bool, list[Any]]]:
        """The parts of ``A & B``, or the bases of an interface, that can have a member: whether that is sure, for ``Omit<A, K>`` may leave it out,
        and the types that the part can be, several for ``A | B``, `_LEFT_OUT` in place of one that leaves it out."""
        for part in c.parts:
            is_sure, options = True, list[Any]()
            for without, types, _ in self._ends_of_part(c, part):
                is_out = self._is_left_out(without, name)
                is_sure &= is_out is not None
                hidden = [self.is_hidden(ty, name) for ty in types]
                is_sure &= without != () or not any(hidden)  # ``Partial<Shop>`` has not what is private in the Shop, and nobody but the Shop names it
                options += [_LEFT_OUT if is_out or (without and is_private) else ty for ty, is_private in zip(types, hidden, strict=True)]
            if any(option != _LEFT_OUT for option in options):
                yield is_sure, options

    def is_hidden(self, ty: Any, name: str) -> bool:
        """Whether a member is a private one of a class, which ``Omit`` and ``Pick`` of it do not have."""
        if ty[0] != "class":
            return False
        found = lambda: bool(ways := self._ways(ty[1], name)) and all(way[-1].hides(name) for way in ways)  # noqa: E731
        return self.worked_out((ty[1], name, "hidden"), found) is True

    def parts_without(self, m: Module, ann: Any) -> list[Any] | None:
        """The parts of ``Pick<T, K> & Till`` that do not hang on a type parameter; None where a type is nothing but one, or has its members and no
        others, ``Partial<T>``, also by a name, ``Update<T>``."""
        for _ in range(_MAX_CHAIN):
            ann = _plain_type(ann)
            if ann is None or (ann.type == "type_identifier" and _type_parameter(ann) is not None):
                return None if ann is not None else []
            if ann.type == "intersection_type":
                return [self.ty_from_annotation(m, part) for part in _joined_types(ann) if not self.parameters_with_members(m, part)]
            name, args = self.library_type(m, ann) if ann.type == "generic_type" else ("", [])
            if args and name in builtin.SAME_MEMBERS:
                ann = args[0]
                continue
            alias = self.alias(m, ann.child_by_field_name("name") or ann) if ann.type in (*_TYPE_NAMES, "generic_type") else None
            if alias is None:
                break
            m, ann = alias[0], alias[1]
        return []

    def leaves_some_out(self, m: Module, value: Any) -> bool:
        """Whether an alias stands for ``Omit<{ .. }, "price">``, or ``Pick``, which is known by the members that are written in it."""
        value = _plain_type(value)
        while value is not None and value.type == "generic_type":
            library, args = self.library_type(m, value)
            if library in ("Omit", "Pick"):
                return True
            value = _plain_type(args[0]) if library in builtin.SAME_MEMBERS and args else None
        return False

    def _ends_of_part(self, c: ClassInfo, part: Any) -> list[tuple[_Without, list[Any], bool]]:
        """Each type that a part can turn out to be, what leaves members of it out, and whether it is only one end of a condition."""
        if (key := (c, extent(part))) not in self._part_ends:
            stands = c.stands_in(part) if c.stands else {}
            ends = self._ends_apart((c.module, part, _known(c.module, stands) if stands else None))
            self._part_ends[key] = [
                (without, _options(self._ty_of([end])), is_open) for without, end, is_open in ends if not _is_no_value(end[1])
            ]
        return self._part_ends[key]

    def _ends_apart(self, ty: _Type) -> list[tuple[_Without, _Type, bool]]:
        """The ends of a type, each with what leaves members out on the way to it: ``Omit`` and ``Pick`` with their names, and with whether it is only one
        end of a condition. In ``T extends unknown ? Omit<T, K> : never`` and in ``Omit<A, K> | B`` that is a matter of each end. One that is written
        with itself is not known."""
        found: list[tuple[_Without, _Type, bool]] = []
        todo: list[tuple[_Without, _Type, bool, tuple[tuple[str, int], ...]]] = [((), ty, False, ())]
        read = 0
        while todo:
            without, one, is_one_of, around = todo.pop()
            read += 1
            if read > _MAX_PARTS_READ:  # ``type A = Omit<B, "x"> | Omit<B, "y">``, and so on for twenty names: a million ways
                return [((), (one[0], None, None), False)]
            for (m, node, given), is_open in self._ends_by_condition(one):
                library, args = self.library_type(m, node) if node is not None and node.type == "generic_type" else ("", [])
                is_open |= is_one_of
                if node is None or library not in ("Omit", "Pick") or len(args) != 2:
                    found.append((without, (m, node, given), is_open))
                elif around.count(place := (m.path, node.start_byte)) > _MAX_INSIDE_ITSELF:  # ``Rest<Rest<Till, "price">, "count">`` comes back, too
                    found.append((without, (m, None, None), is_open))
                else:
                    todo.append(((*without, (library, (m, args[1], given))), (m, args[0], given), is_open, (*around, place)))
        return found

    def _ends_by_condition(self, ty: _Type) -> Iterator[tuple[_Type, bool]]:
        """The ends of a type, and whether each is only one of several: of ``Mode extends "edit" ? A : B`` the one that counts where the mode is known."""
        todo, seen = [(ty, False)], set[tuple[str, int]]()
        while todo:
            one, is_one_of = todo.pop()
            ends = _Ends(self, [one], apart=True, names=True)
            for end, is_open in zip(ends.found, ends.is_open, strict=True):
                m, node, given = end
                if node is None or node.type != "conditional_type":
                    yield end, is_open or is_one_of
                elif (decided := self._decided(end)) is not None and (m.path, node.start_byte) not in seen:
                    seen.add((m.path, node.start_byte))
                    todo.append(((m, node.child_by_field_name("consequence" if decided else "alternative"), given), is_open or is_one_of))
                else:
                    yield from ((each, True) for each in _Ends(self, [end], apart=True).found)

    def _decided(self, condition: _Type) -> bool | None:
        """Which way ``X extends Y ? A : B`` goes, where X is one literal, ``true`` or ``"edit"``, and Y some of them; None where that is not known."""
        m, node, given = condition
        sides = (_Ends(self, [(m, node.child_by_field_name(side), given)], apart=True).found for side in ("left", "right"))
        asked, by = ([_literal(end) for _, end, _ in found] for found in sides)
        return asked[0] in by if len(asked) == 1 and None not in (*asked, *by) and not _inferred(node.child_by_field_name("right")) else None

    def _is_left_out(self, without: _Without, name: str) -> bool | None:
        """Whether ``Omit<Till, "price">`` or ``Pick<Till, "count">`` says that a member is not there: another part has it. None where the names
        cannot be read."""
        answer: bool | None = False
        for library, names in without:
            is_named = self.has_key(names, name)
            if is_named is None:
                answer = None
            elif is_named == (library == "Omit"):
                return True
        return answer

    def in_each(self, c: ClassInfo, name: str) -> frozenset[ClassInfo]:
        """The types whose member of that name each value of this type has: that of ``A`` and that of ``B`` for ``A & B``, neither for ``A | B``."""
        return self.worked_out((c, name, "in each"), lambda: self._in_each(c, name)) or frozenset()

    def _in_each(self, c: ClassInfo, name: str) -> frozenset[ClassInfo]:
        if not c.joined and c.declares(name):
            return frozenset({c})
        if not c.joined and not c.parts:
            return self.in_each(base, name) if (base := self.base_of(c)) is not None else frozenset()
        found = frozenset({c}) if c.joined and c.declares(name) else frozenset[ClassInfo]()
        for is_sure, options in self._parts_for(c, name):
            each = [
                self.in_each(option[1], name) if option[0] == "class" else frozenset[ClassInfo]() for option in options
            ]
            of_part = frozenset.intersection(*each) if is_sure and each else frozenset[ClassInfo]()
            if c.joined:
                found |= of_part
            elif any(option[0] == "class" and self._ways(option[1], name) for option in options):
                return of_part  # the first base that has it; where that may leave it out it can be the next one
        return found

    def parameters_with_members(self, m: Module, ann: Any, around: frozenset[tuple[str, int]] = frozenset()) -> dict[int, Any]:
        """The type parameters whose members a type has: T of ``T & { more: 1 }`` and ``Partial<T>``, also by a name, ``Update<T>``; not that of
        ``{ items: T[] }``."""
        found, todo = dict[int, Any](), [ann] if ann is not None else []
        while todo:
            node = todo.pop()
            if node.type in _TYPE_NAMES and (parameter := _type_parameter(node)) is not None:
                found[parameter.id] = parameter
            elif node.type in ("type_annotation", "parenthesized_type", "readonly_type", "union_type", "intersection_type"):
                todo += node.named_children
            elif node.type == "generic_type":
                name, args = self.library_type(m, node)
                if name in builtin.SAME_MEMBERS:
                    todo += args[:1]
                elif not name and (alias := self.alias(m, node.child_by_field_name("name"))) is not None:
                    at, value, parameters = alias
                    if (place := (at.path, value.start_byte)) not in around:
                        inner = self.parameters_with_members(at, value, around | {place})
                        todo += [arg for arg, parameter in zip(_type_arguments(node), parameters, strict=False) if parameter.id in inner]
        return found

    def has_key(self, names: _Type, name: str, around: frozenset[tuple[str, int]] = frozenset()) -> bool | None:
        """Whether this is one of the names in ``Omit<Till, "price" | keyof Shop>``; None where nobody can say."""
        texts, others = self._names_of(names)
        found = [(self._is_key(end, name, around), is_open) for end, is_open in others]
        if name in texts:
            found.append((True, texts[name]))
        if (True, False) in found:
            return True
        return False if all(answer is False for answer, _ in found) else None  # a K that extends ``"price" | "count"`` can be one of them

    def _names_of(self, names: _Type) -> tuple[dict[str, bool], list[tuple[_Type, bool]]]:
        """The texts among the names, each with whether only a condition gives it, and all other ends. Read once: a type can have thousands."""
        if (place := _place(names)) not in self._texts:
            ends, texts, others = _Ends(self, [names], names=True), dict[str, bool](), list[tuple[_Type, bool]]()
            for end, is_open in zip(ends.found, ends.is_open, strict=True):
                text = _fixed_text(end[1].named_children[0]) if end[1] is not None and end[1].type == "literal_type" else None
                if text is None or "\\" in text:
                    others.append((end, is_open))
                else:
                    texts[text] = is_open and texts.get(text, True)
            if len(self._texts) > _MAX_KEPT:
                self._texts.clear()
            self._texts[place] = texts, others
        return self._texts[place]

    def _is_key(self, end: _Type, name: str, around: frozenset[tuple[str, int]]) -> bool | None:
        m, node, given = end
        if isinstance(node, _Known):
            if node.ty is None or node.ty[:2] != _NAMES_ASKED:
                return None
            return True if name in node.ty[2] else None if name in node.ty[3] else False
        if node is None or (m.path, node.start_byte) in around or len(around) > _MAX_CONDITIONS:
            return None
        if node.type == "predefined_type" and _text(node) == "string":
            return True
        if node.type == "template_literal_type":
            return _is_of_the_form(node, name)
        around |= {(m.path, node.start_byte)}
        if node.type == "conditional_type":
            return self._is_key_by_condition(end, name, around)
        if node.type == "generic_type":
            library, args = self.library_type(m, node)
            if library not in ("Exclude", "Extract") or len(args) != 2:
                return None
            of, by = (self.has_key((m, arg, given), name, around) for arg in args)
            return False if of is False or by is (library == "Exclude") else None if None in (of, by) else True
        if node.type != "index_type_query":
            return None
        of = _plain_type(next(iter(node.named_children), None))
        is_named = of is not None and of.type in _TYPE_NAMES and given is not None and _text(of) in given.names
        is_more = (
            of is not None and not is_named and _type_parameter(of) is not None
        )  # a type parameter is what it extends, or more than that
        answers = list[tuple[bool | None, bool]]()
        for without, one, is_open in self._ends_apart((m, of, given)):
            if _is_no_value(one[1]):  # ``keyof (Till | undefined)`` has no name
                answers.append((False, is_open))
                continue
            ty = self._ty_of([one]) if (is_out := self._is_left_out(without, name)) is not True else None
            has = False if is_out else self.has_member(ty[1], name) if ty is not None and ty[0] == "class" else None
            answers.append((None if is_out is None and has else has, is_open))
        answer = _in_all(answers)
        return None if is_more and answer is False else answer

    def _is_key_by_condition(self, end: _Type, name: str, around: frozenset[tuple[str, int]]) -> bool | None:
        """Whether ``T extends U ? never : T``, which is ``Exclude<T, U>``, has a name; and ``Mode extends "edit" ? "id" : "price"`` where the mode is
        known. For any other condition both ends have to say the same."""
        m, node, given = end
        asked, by, *ends = (node.child_by_field_name(part) for part in ("left", "right", "consequence", "alternative"))

        def has(part: Any) -> bool | None:
            return self.has_key((m, part, given), name, around)

        is_each = asked.type in _TYPE_NAMES and given is not None and _text(asked) in given.names  # of ``"a" | "b"`` the condition asks each
        if is_each and all(_text(part) in (_text(asked), "never") for part in ends):
            if not (of := has(asked)) or (is_by := has(by)) is None:
                return of if of is not None and (not of or _text(ends[0]) == _text(ends[1]) != "never") else None
            return _text(ends[not is_by]) != "never"
        if is_each and any(_text(asked) in _names_in(part) and _text(part) != _text(asked) for part in ends):
            each = _Ends(self, [(m, asked, given)], apart=True).found  # ``T extends unknown ? keyof T : never`` has the names of each part
            if len(each) != 1 or each[0][1] is None:
                return None
        if _inferred(by):  # ``T extends { key: infer K } ? K : never``: no name that K cannot be, and nobody knows whether T is of the form
            return False if all(self._is_key(one, name, around) is False for one in _Ends(self, [end]).found) else None
        if (decided := self._decided(end)) is not None:
            return has(ends[not decided])
        one, other = map(has, ends)
        return one if one is other else None

    def has_member(self, c: ClassInfo, name: str) -> bool | None:
        """Whether each value of a type has a member of that name which all can see, as ``keyof`` asks; None where nobody can say."""
        return self.worked_out((c, name, "has"), lambda: self._has_member(c, name))  # ``interface Till extends Omit<Shop, keyof Till>``

    def _has_member(self, c: ClassInfo, name: str) -> bool | None:
        if c.declares(name):
            return not c.hides(name)
        in_brackets = any(key.startswith("[") and not key.startswith("[Symbol.") for key in (*c.fields, *c.functions))
        if c.entries is not None or in_brackets:  # ``[id: string]: Till`` names all of them, ``[K in Names]: Till`` some, ``[KEY]: Till`` one
            return None
        if not c.parts:
            base = self.base_of(c)
            return self.has_member(base, name) if base is not None else None if c.heritage is not None else False
        answers = set[bool | None]()
        for part in c.parts:
            each = list[tuple[bool | None, bool]]()
            for without, types, is_open in self._ends_of_part(c, part):
                is_out = self._is_left_out(without, name)
                for ty in types if not is_out else ():
                    has = self.has_member(ty[1], name) if ty is not None and ty[0] == "class" else None
                    each.append((None if is_out is None and has else has, is_open))
                each += [(False, is_open)] if is_out else []
            answers.add(_in_all(each))
        return True if True in answers else None if None in answers else False

    def alias(self, m: Module, ref: Any) -> tuple[Module, Any, list[Any]] | None:
        """What a name of the project stands for that ``type`` gives to a type: where, the type, and the parameters of the alias."""
        b = self.bind_reference(m, ref)
        value = b[1].types.get(b[2]) if b is not None else None
        if b is None or value is None or value.parent.type != "type_alias_declaration":
            return None
        declared = value.parent.child_by_field_name("type_parameters")
        return b[1], value, [p for p in declared.named_children if p.type != "comment"] if declared is not None else []

    @staticmethod
    def arguments(m: Module, node: Any, given: _Given | None, at: Module, parameters: list[Any], inside: _Given) -> Iterator[_Type]:
        """What stands for each parameter of an alias where it is named, ``Rest<Till>``: the type that is written there, or the default."""
        args = _type_arguments(node)
        for index, parameter in enumerate(parameters):
            default = parameter.child_by_field_name("value")
            yield (m, args[index], given) if index < len(args) else (at, default.named_children[0] if default is not None else None, inside)

    def choices(self, c: ClassInfo, name: str) -> list[str]:
        """The methods called *name* where several parts of ``A & B`` have one: they are overloads, and only the type checker
        knows which one a call takes. Also the one of a known part, where another part is not known and may have one, too."""
        sure = self._ways(c, name)
        ways = self._ways(c, name, known=True) or [] if sure is None else sure
        return [way[-1].methods[name] for way in ways if name in way[-1].methods] if sure is None or not _is_one(ways, name) else []

    @cached_property
    def used_uncalled(self) -> set[str]:
        """The names that functions and methods have anywhere: only a member with one of them is looked up where nothing calls it."""
        kinds = (NodeKind.METHOD, NodeKind.FUNCTION)
        return {n.name for nodes in self.nodes_by_file.values() for n in nodes if n.kind in kinds}

    @cached_property
    def fields(self) -> set[str]:
        """The names that fields have anywhere."""
        return {n.name for n in self.graph.iter_nodes() if n.kind == NodeKind.FIELD} | self._external_keys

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

    def returned(
        self, functions: list[tuple[Module, Node | None]], args: list[Any], on: _On | None = None, read: _InCall | None = None
    ) -> Any:
        """What a call with these arguments returns: the type all overloads that can take them agree on. They are tried in the
        order in which they are written, and the first that surely takes the arguments is the last to be looked at. *on*: for a method,
        the class that has it and the class it is called on. *read*: what a result is in this call, ``one<T>(x: T): T``."""
        types = []
        for m, f in functions:
            if f is None:
                types.append(None)
            elif _accepts(self, m, f, args):
                ret = f.child_by_field_name("return_type")
                if (plain := _plain_type(ret)) is not None and plain.type == "predefined_type" and _text(plain) in _NO_VALUE:
                    continue  # nobody can use what it returns
                written = ret is not None or f.child_by_field_name("body") is None
                around = on[0].stands_in(ret) if on is not None else {}
                asked = read(m, f, ret, around) if read is not None and ret is not None else self.ty_in_call(m, ret, around)
                types.append(asked if written else self.inferred(m, f, on))
                if self.surely_takes(m, f, args):
                    break
        return _agreed(types)

    def surely_takes(self, m: Module, function: Any, args: list[Any]) -> bool:
        """Whether a signature takes these arguments, whatever they are: ``any``, ``unknown``, a type parameter that extends nothing
        and stands for one of them only, or the kind of a literal."""
        if any(a.type == "spread_element" for a in args) or not _takes_count(function, len(args)):
            return False
        types = [_plain_type(_parameter_type(function, i)) for i in range(len(args))]
        names = [_text(t) for t in types]
        for ann, arg in zip(types, args, strict=True):
            parameter = _type_parameter(ann) if ann is not None and ann.type == "type_identifier" else None
            if parameter is not None and parameter.child_by_field_name("constraint") is None and names.count(_text(ann)) == 1:
                continue
            anything = ann is not None and ann.type == "predefined_type" and _text(ann) in ("any", "unknown")
            if not anything and self.takes(m, ann, arg) is not True:
                return False
        return True

    def typed_signatures(self, c: ClassInfo, name: str) -> tuple[Module, list[Any]] | None:
        """``signatures_of`` a member with a declared type, read when it is needed: an update traces changed files only,
        and they call members of the unchanged ones."""
        if name not in c.signatures:
            member = c.typed.get(name)
            declared = member if member is None or member.type in _METHOD_SIGNATURES else member.child_by_field_name("type")
            c.signatures[name] = self.signatures_of(c.module, declared)
        return c.signatures[name]

    def method_return(self, c: ClassInfo, name: str, args: list[Any], read: _InCall | None = None) -> Any:
        for k in self._chain(c, name):
            if name in k.functions:
                return self.returned(_overloads(k.module, k.functions[name]), args, (k, c), read)
            if name in k.returns:
                return self.ty_from_annotation(k.module, k.returns[name])
            if (signature := self.typed_signatures(k, name)) is not None:
                m, returns = signature
                return _agreed([self.ty_inside(k, m, ret) for ret in returns])
            if name in k.methods:
                return None
        return None

    def field_ty(self, c: ClassInfo, name: str) -> Any:
        """The type of a field: the written one, or that of each value which the class or a base of it puts there."""
        values: list[tuple[ClassInfo, Any]] = []
        for k in self._chain(c, name):
            how, node = k.fields.get(name, ("", None))
            if how in ("ann", "method"):
                return self.ty_inside(k, k.module, node) if how == "ann" else None
            values += [(k, value) for value in ([node] if how == "expr" else []) + self.set_on_this(k).get(name, []) if (k, value) not in values]
        if not values and len(ways := self._ways(c, name) or []) > 1:  # both parts of ``A & B`` have it, and it has both types
            own = [(way[-1], *way[-1].fields.get(name, ("", None))) for way in ways]
            return _agreed([self.ty_inside(k, k.module, node) if how == "ann" else None for k, how, node in own])
        return self.worked_out((c, name), lambda: self._field_ty(values)) if values else None

    def _field_ty(self, values: list[tuple[ClassInfo, Any]]) -> Any:
        types: list[Any] = []
        first = None  # TypeScript lets only what fits the first value take its place
        for k, value in values:
            walker = _Walker(self, k.module)
            if k.body is not None:
                walker.classes_at[k.body.parent.id] = k.whose or k
            ty = walker.infer_there(value) if value is not None else None
            if ty is None and value is not None and self.is_nothing(k.module, _unwrap(value)):
                ty = _NOTHING
            if ty is None and first is not None:
                if value is None or walker.is_untyped(value):
                    types.append(None)
                ty = first
            elif first is None and ty is not None and k.module.typed:
                first = ty if all(option[0] in _OF_A_TYPE for option in (ty[1] if ty[0] == "one of" else [ty])) else None
            types.append(self.seen_by_all(k.module, ty))
        return _agreed(types)

    def set_on_this(self, c: ClassInfo) -> dict[str, list[Any]]:
        """Field -> each value that a method of a class puts there, ``this.store = new Store()``; None for one that is not written
        there alone, ``[this.store] = stores``. Of a class itself also what any code of its file puts there: ``Shop.store = new Store()``."""
        if c not in self._set_on_this:
            self._set_on_this[c] = found = _set_on_this(c) if c.body is not None else {}
            for member, value in self._set_by_name(c):
                found.setdefault(member, []).append(value)
        return self._set_on_this[c]

    def _set_by_name(self, c: ClassInfo) -> Iterator[tuple[str, Any]]:
        """What code of its file puts into a class itself, by its name: the field, and the value."""
        m, body = c.module, c.body
        if c.whose is None or body is None:
            return
        for at, _, call in m.written.get(c.name, ()):
            place = m.tree.root_node.descendant_for_byte_range(at, at + 1)
            if call is not None or self.scope_around(m, place, c.name) != self.scope_around(m, body.parent, c.name):
                continue  # another one of that name
            while place.type not in _ASSIGNS:
                place = place.parent
            taken = _taken(_unwrap(place.child_by_field_name("left")))
            if taken is not None and _text(_unwrap(taken[0])) == c.name:
                yield taken[1], _value_set(place)

    def flow(self, m: Module, name: str, scope: Any) -> Flow | None:
        """How the values of a variable follow one another; None when it keeps its first one."""
        flow = self.variable(m, name, scope) if name in m.assigned or name in m.mutable_functions else None
        return flow if flow is not None and flow.values > 1 else None

    def variable(self, m: Module, name: str, scope: Any) -> Flow:
        flows, key = self._flows[m.path], (extent(scope), name)
        if key not in flows:
            flow = flows[key] = Flow(self.marks(m), scope, name, lambda node: self.bound_in(m, node), callable_guards=True)
            if bindings := m.mutable_functions.get(name):
                flow.track_iterated = any(
                    (declaration.start_point.row + 1, declaration.start_point.column) in bindings for declaration in flow.declarations
                )
        return flows[key]

    def marks(self, m: Module) -> Marks:
        if m.path not in self._marks:
            self._marks[m.path] = Marks(m.tree.root_node)
        return self._marks[m.path]

    def checks(self, m: Module) -> dict[tuple[str, ...], list[Check]]:
        if m.path not in self._checks:
            self._checks[m.path] = checks_of(m.checks, self.marks(m))
        return self._checks[m.path]

    def is_one(self, c: ClassInfo, cls: ClassInfo) -> bool:
        """Whether a type is a class or built on it: a class by what it extends, an interface by any of its bases, ``A & B`` by any of its parts."""
        if c is cls or (c.node_id is not None and c.node_id == cls.node_id):
            return True
        return self.worked_out((c, cls, "is one"), lambda: self._is_built_on(c, cls)) is True

    def _is_built_on(self, c: ClassInfo, cls: ClassInfo) -> bool:
        if (base := self.base_of(c)) is not None and self.is_one(base, cls):
            return True
        for part in c.parts:  # of what stands for a T nobody can say here whether it is a copy
            ends = _Ends(self, [(c.module, part, None)], left=_COPIES).found
            types = [option for end in ends for option in _options(None if self._is_copy(end) else self._ty_of([end]))]
            if types and all(ty[0] == "class" and self.is_one(ty[1], cls) for ty in types):  # of a part that can be several types each has to be one
                return True
        return False

    def _is_copy(self, end: _Type) -> bool:
        """Whether a type has the members of another one and is not built on it: ``Partial<Dog>``."""
        m, node, _ = end
        return node is not None and node.type == "generic_type" and self.library_type(m, node)[0] in _COPIES

    def leaves_room(self, option: Any, cls: ClassInfo) -> bool:
        """Whether a value of a type can be any instance of a class: nobody could read the type, or the class is built on it. Of a type from
        outside that is said of each class that is built on one."""
        if option[0] == "class":
            return not self.is_one(option[1], cls) and self.is_one(cls, option[1])
        return option == _UNKNOWN or ((option == _FAR or option[0] in _OF_A_TYPE) and self.is_built_outside(cls))

    def is_built_outside(self, c: ClassInfo) -> bool:
        """Whether the bases of a class lead to one that is none of the project's, or that cannot be followed."""
        for _ in range(_MAX_CHAIN):
            base = self.base_of(c)
            if base is None:
                return c.heritage is not None
            c = base
        return True

    def after_writes(self, m: Module, function: Any, name: str, ty: Any, home: Any = None) -> Any:
        """The type of a variable that holds an object, when a function or file also writes to it: a member that
        ``book.stamp = other`` replaces may be the first one or another, and a list has what is put into it, too. *home*: the function
        or block that declares the variable, None for the file."""
        ty = self.with_added(m, home, name, ty)
        if not _has_object(ty):
            return ty
        writes = m.written.get(name)
        if not writes:
            return ty
        first = bisect_left(writes, function.start_byte, key=itemgetter(0))
        last = bisect_left(writes, function.end_byte, lo=first, key=itemgetter(0))
        if first == last:
            return ty
        written = self.worked_out(
            ("written_member_names", m.path, name, first, last),
            lambda: {
                member
                for _, member, call in writes[first:last]
                if call is None or self.of_library(m, call.child_by_field_name("function")) in builtin.WRITES_FIRST_ARGUMENT
            },
        )
        if not written:
            return ty
        options = ty[1] if ty[0] == "one of" else [ty]
        kept = [
            (*o[:2], {k: v for k, v in o[2].items() if None not in written and k not in written}, *o[3:]) if o[0] == "obj" else o
            for o in options
        ]
        return _agreed([ty, *kept])

    def with_added(self, m: Module, home: Any, name: str, ty: Any) -> Any:
        """The type of a list in a variable, with what ``list.push(x)`` and the like put into it. JavaScript lets whoever gets the list
        put anything there; TypeScript only what fits."""
        lists = [option for option in _options(ty) if option[0] == "elem"]
        if not lists:
            return ty
        key = (m.path, extent(home) if home is not None else None, name)
        if key not in self._added:
            self._added[key] = []  # ``queue.push(queue.shift())`` adds nothing new
            self._added[key] = self._added_to(m, home, name)
            self._filled.pop(key, None)
        elif key in self._filled and self._filled[key][0] == ty:
            return self._filled[key][1]
        item = _agreed([*(option[1] for option in lists), *self._added[key]])
        others = [option for option in _options(ty) if option[0] != "elem"]
        filled = _agreed([*others, ("elem", item)]) if item is not None and item != _NOTHING else _agreed(others) if others else None
        self._filled[key] = (ty, filled)
        return filled

    def _added_to(self, m: Module, home: Any, name: str) -> list[Any]:
        """The types of what is put into a list, None for one that is not known."""
        found: list[Any] = []
        walker = _Walker(self, m)
        places = [p for p in self.marks(m).places(name, home if home is not None else m.tree.root_node) if self.scope_of(m, p) == home]
        in_one = len({_function_around(place).id for place in places}) == 1
        for place in places:
            if _is_plain(m) and not self._keeps(walker, place, in_one):
                found.append(None)  # whoever has it now may put more into it
            for value in _put_in(place, place.parent):
                if value.type == "spread_element":
                    ty = walker.infer_there(value.named_children[0])
                    found.append(ty[1] if ty is not None and ty[0] == "elem" else None)
                else:
                    found.append(walker.infer_there(value))
        return found

    def _keeps(self, walker: _Walker, name: Any, in_one: bool) -> bool:
        """Whether the code around the name of a list declares it, fills it or reads it, and gives it to nobody who could put more into it.
        *in_one*: only one function has the name, so nothing reads the list any more once that function has given it back."""
        value, around = name, name.parent
        while around is not None:
            kind = around.type
            if value != name and _put_in(value, around):
                return False  # ``list.reverse().push(x)``
            if kind == "member_expression":
                prop = _text(around.child_by_field_name("property"))
                if not _is_called(around):
                    return prop == "length"
                after = builtin.ARRAY_HANDS_ITSELF.get(prop)
                if after is not None:
                    functions = [f for argument in _arguments(around.parent)[:1] for _, f in walker.given_functions(argument)]
                    return bool(functions) and all(f is not None and _never_takes(f, after) for f in functions)
                if prop not in builtin.ARRAY_ITSELF:
                    return prop in builtin.ARRAY_METHODS
                around = around.parent
            elif kind == "binary_expression":
                operator = _text(around.child_by_field_name("operator"))
                if operator not in ("||", "??", "&&") or (operator == "&&" and around.child_by_field_name("left") == value):
                    return True  # a list is never false: ``list && x`` is ``x``
            elif kind == "ternary_expression":
                if around.child_by_field_name("condition") == value:
                    return True
            elif kind == "variable_declarator" and around.child_by_field_name("name") == value:
                return around.parent.parent.type != "export_statement"
            elif kind in ("variable_declarator", "assignment_expression"):
                into = around.child_by_field_name("name" if kind == "variable_declarator" else "left")
                return into.type == "array_pattern"  # ``const [first] = list``
            elif kind == "template_substitution":
                return around.parent.parent.type != "call_expression"
            elif kind == "return_statement" or (kind == "arrow_function" and around.child_by_field_name("body") == value):
                return in_one
            elif kind in _BINDS and kind != "export_specifier":
                return around.child_by_field_name(_BINDS[kind]) != value
            elif kind not in _SAME_VALUE:
                return kind in _LOOKS_AT or kind in ("arrow_function", "object_pattern")
            value, around = around, around.parent
        return False

    def seen_by_all(self, m: Module, ty: Any) -> Any:
        """The type of a value in a field or an object: in JavaScript any code that has this one may put more into a list there."""
        if ty is None or not _is_plain(m):
            return ty
        return _agreed([("elem", _agreed([option[1], None])) if option[0] == "elem" else option for option in _options(ty)])

    def bound_in(self, m: Module, node: Any) -> dict[str, int | None]:
        """``_bound_names``, read once per node."""
        bound, key = self._bound[m.path], (node.type, node.start_byte, node.end_byte)
        if key not in bound:
            bound[key] = _bound_names(node)
        return bound[key]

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

    def worked_out(self, key: tuple, compute: Callable[[], Any], *, retain_cycles: bool = True) -> Any:
        """The type *compute* gives, worked out once. One that needs itself is not known, and neither is any other of
        that circle, whichever of them is asked for first."""
        if key in self._types:
            self._low = min(self._low, self._open.get(key, self._low))
            return self._types[key]
        if key in self._in_hand or len(self._in_hand) >= _MAX_ASKED:
            self._low = min(self._low, self._in_hand.get(key, self._low))
            return None
        at, before = len(self._in_hand), self._low
        self._in_hand[key], self._low = at, at + 1
        ty = compute()
        del self._in_hand[key]
        low = self._low
        if low <= at and not retain_cycles:
            # The result may use a base case, but cannot be reused after a different entry into the cycle.
            self._low = min(before, low)
            return ty
        self._types[key] = ty if low > at else None
        if low < at:
            self._open[key] = low
        else:
            self._open = {k: v for k, v in self._open.items() if v < at}
        self._low = min(before, low)
        return self._types[key]

    def as_written(self, ty: Any, declared: Any) -> Any:
        """The type of a value in a variable with a written type: it has to fit that, so what nobody knows of it is one of those written. The same
        for ``A & B`` that is none of them: what ``make(): Box & { made: true }`` gives is a Box or a Cup for ``let box: Box | Cup``. And for an
        interface with several bases: the first that has a member need not be the one that is written."""
        if ty is None or declared is None:
            return ty or declared
        written = _options(declared)
        known = [o for o in _options(ty) if o[0] != "unknown" and (o in written or o[0] != "class" or not (o[1].joined or len(o[1].parts) > 1))]
        return ty if len(known) == len(_options(ty)) else _agreed([*known, declared])

    def variable_ty(self, m: Module, name: str) -> Any:
        return self.worked_out((m.path, name), lambda: self._variable_ty(m, name))

    def _variable_ty(self, m: Module, name: str) -> Any:
        flow = self.flow(m, name, m.tree.root_node) if name in m.variables or name in m.taken else None
        if flow is not None:
            return _Walker(self, m).held(flow, flow.at_last())
        ann, value = m.variables.get(name, (None, None))
        ty = self.ty_from_annotation(m, ann) if ann is not None else None
        declared = ty  # of ``A | B``, the value says which one it is
        if _may_be_several(ty) and value is not None:
            ty = _Walker(self, m).infer(value)
            if _has_object(ty) and ann is not None:
                ty = None  # another object may take its place
            return self.as_written(self.after_writes(m, m.tree.root_node, name, ty), declared)
        if name in m.taken:
            pattern, value = m.taken[name]
            walker = _Walker(self, m)
            written = self.ty_from_annotation(m, pattern.parent.child_by_field_name("type"))
            return walker.destructured(pattern, written or walker.infer(value), value).get(name)
        return ty

    def value_ty(self, b: tuple | None) -> Any:
        """The type of a module-level binding used as a value."""
        if b is None:
            return None
        if b[0] in ("ns", "package"):
            return b
        _, m, name, *property_ = b
        if b[0] == "cjs":
            if property_:
                if property_[0] is False:
                    return self.commonjs_class_choice(m, name)
                return self.worked_out(("cjs_export_property", m.path, name), lambda: self.commonjs_written_value(m, name))
            if name == "default":
                value = self.commonjs_value(m)
                if self.commonjs_reexport(m, self.whole_export(m)) is not None and not any(
                    item[0] in ("static", "function", "held") for item in _options(value)
                ):
                    return "ns", m, True
                return value
            return self.commonjs_member_value(m, name)
        if name in m.variables and (ty := self.variable_ty(m, name)) is not None:
            return ty
        if name in m.classes and not m.classes[name].shape:
            return ("static", m.classes[name])
        is_function = name in m.functions and name in m.decls and name not in m.assigned
        is_installed = name.startswith("module.exports.") and name in m.decls
        return ("held", m.decls[name]) if is_function or is_installed else None

    def return_ty(self, b: tuple | None, args: list[Any], read: _InCall | None = None) -> Any:
        if b is not None and b[0] == "package":
            return _then(b, "()")
        if b is not None and b[0] == "cjs":
            return self.returned(self.functions_named(b), args, read=read)
        if b is None or b[0] != "local":
            return None
        _, m, name = b
        if (flow := self.flow(m, name, m.tree.root_node)) is not None and m.variables.get(name, (None, None))[0] is None:
            each = [self.set_to(m, name, held) for held in sorted(flow.at_last(), key=lambda h: h.node.start_byte if h.node is not None else -1)]
            return _agreed([self.given_back(at, f) for held in each for at, f in held])
        functions = self.functions_named(b)
        if any(f is None or f.child_by_field_name("return_type") is not None for _, f in functions):
            return self.returned(functions, args, read=read)
        decl = self._decl_node(m, name)
        return self.inferred(m, decl) if decl is not None else None

    def constructor_argument(self, bound: tuple | None) -> int | None:
        """Which argument supplies the constructor for a CommonJS helper's return value."""
        if bound is None or bound[0] != "local":
            return None
        _, m, name = bound
        if m.typed or name in m.assigned or not self.commonjs_exports(m).values:
            return None
        function = self._decl_node(m, name)
        if function is None or m.source.find(b"constructor", function.start_byte, function.end_byte) < 0:
            return None
        return self.worked_out(("constructor_argument", m.path, extent(function)), lambda: self._constructor_argument(m, function))

    def _constructor_argument(self, m: Module, function: Node) -> int | None:
        if "generator" in function.type or any(child.type == "async" for child in function.children):
            return None
        results = self.results(m, function)
        if len(results) != 1 or (value := _unwrap(results[0])) is None:
            return None
        if value.type == "identifier":
            home = self.scope_of(m, value)
            if home is None or not (function.start_byte <= home.start_byte < function.end_byte):
                return None
            held = self.variable(m, _text(value), home).at(value)
            if not held or len(held) != 1:
                return None
            how, node = next(iter(held))
            value = _unwrap(node.child_by_field_name("value") if how == "declared" and node is not None else node if how == "set" else None)
        if value is None or value.type != "new_expression" or (constructor := _unwrap(value.child_by_field_name("constructor"))) is None:
            return None
        taken = _taken(constructor)
        if taken is None or taken[1] != "constructor" or (parameter := taken[0]) is None or parameter.type != "identifier":
            return None
        name = _text(parameter)
        if self.scope_of(m, parameter) != function or _assigned_in(m, function, name):
            return None
        if any(function.start_byte <= at < function.end_byte and field in (None, "constructor") for at, field, _ in m.written.get(name, ())):
            return None
        return next((i for i, p in enumerate(_parameters(function)) if _text(p.child_by_field_name("pattern") or p) == name), None)

    def set_to(self, m: Module, name: str, held: Held) -> list[tuple[Module, Node | None]]:
        """The functions that a name of a file can stand for by one of its values: ``open = () => new Box()``, ``open = other``."""
        if held.how == "nothing":
            return []
        if held.how == "own":
            return [(m, self._decl_node(m, name))]
        value = held.node if held.how == "set" else held.node.child_by_field_name("value") if held.how == "declared" and held.node is not None else None
        value = _unwrap(value)
        if value is not None and value.type == "identifier" and _text(value) != name:
            return self.functions_named(self.bind_module_name(m, _text(value))) or [(m, None)]
        return [(m, value if value is not None and value.type in _FUNCTIONS else None)]

    def inferred(self, m: Module, function: Any, on: _On | None = None) -> Any:
        """The type of what a function without a return annotation returns: of an object literal (``return { save }``), so
        that ``x = f(); x.save()`` links to the function ``save`` that the member holds, or of any other value."""
        inherited = on if on is not None and on[0] is not on[1] else None
        key = (m.path, function.start_byte, function.end_byte, *(inherited[1:] if inherited is not None else ()))
        return self.worked_out(key, lambda: self._inferred(m, function, inherited))

    def _inferred(self, m: Module, function: Any, on: _On | None) -> Any:
        if "generator" in function.type or any(c.type in ("*", "get", "set") for c in function.children):
            return None  # a call of a generator gives its iterator
        if not shows_its_body(function):
            return None
        ty = _agreed([_Walker(self, m, called_on=on).infer_there(v) for v in self.results(m, function)])
        is_async = any(c.type == "async" for c in function.children)
        return ("promise", ty) if ty and is_async and ty[0] != "promise" else ty

    def results(self, m: Module, function: Any) -> list[Any]:
        """The values a function returns, each branch of ``a ? b : c``; none for nothing: a call on it runs nothing."""
        found, todo = [], returned_by(function)
        while todo:
            value = todo.pop(0)
            inner = _unwrap(value)
            if inner.type == "ternary_expression" and _cast_type(value) is None:
                todo += [inner.child_by_field_name("consequence"), inner.child_by_field_name("alternative")]
            elif not self.is_nothing(m, inner):
                found.append(value)
        return found

    def object_members(
        self, m: Module, obj: Any, infer: Callable[[Any], Any] = lambda value: None, *,
        block_bindings: Container[tuple[Node | None, str]] = (),
    ) -> dict[str, Any]:
        """Name -> function (its node id) or type of the members an object literal shows, None where that is not known.
        The last one of a name counts, and a spread or a computed name may replace any before it."""
        def named(value: Node) -> Any:
            if block_bindings and value.type in ("identifier", "shorthand_property_identifier"):
                if (self.scope_of(m, value), _text(value)) in block_bindings:
                    return _UNKNOWN
            return self.member_function(m, value) or infer(value)

        members: dict[str, Any] = {}
        for p in obj.named_children:
            if p.type == "comment":
                continue
            key = p if p.type == "shorthand_property_identifier" else p.child_by_field_name("key") or p.child_by_field_name("name")
            if key is None or key.type == "computed_property_name":
                members = dict.fromkeys(members)
            elif key is p:
                members[_text(p)] = named(p)
            elif any(c.type in ("get", "set") for c in p.children):
                members[_member_at(p)[1]] = None  # what a getter gives is not known
            else:
                value = _unwrap(p.child_by_field_name("value")) if p.type == "pair" else p
                written = p.type == "method_definition" or value.type in _FUNCTIONS
                if written:
                    installed = m.assigned_functions.get((value.start_point.row + 1, value.start_point.column))
                    members[_member_at(p)[1]] = m.members.get(_member_at(p)) or installed
                elif value.type == "object":
                    members[_member_at(p)[1]] = ("obj", (m.path, value.start_byte), self.object_members(m, value, infer, block_bindings=block_bindings))
                else:
                    members[_member_at(p)[1]] = named(value)
        return members

    def member_function(self, m: Module, value: Any) -> str | None:
        """The function a name in an object literal stands for: one declared around the object or one of a module."""
        if value.type not in ("identifier", "shorthand_property_identifier"):
            return None
        scope = self.scope_of(m, value)
        if scope is not None:
            name = _text(value)
            if _assigned_in(m, scope, name):
                return None
            line = self.bound_in(m, scope)[name]
            if line is not None:
                return m.nested.get((line, name))
            if scope.type in _FUNCTIONS:
                held = {
                    nid for declaration in self.variable(m, name, scope).declarations
                    if declaration.type == "variable_declarator"
                    and (nid := m.nested.get((declaration.start_point.row + 1, name))) is not None
                }
                return held.pop() if len(held) == 1 else None
            return None
        b = self.bind_module_name(m, _text(value))
        return b[1].decls.get(b[2]) if b is not None and b[0] == "local" and b[2] in b[1].functions else None

    def function_of_symbol(self, symbol: str) -> tuple[Module, Node] | None:
        """The callable syntax of an exact graph target, including a function held by an object."""
        node = self.graph.get_node(symbol)
        if node is None or (module := self.module(node.file_path)) is None:
            return None
        if module.path not in self._function_nodes:
            walker = _Walker(self, module)
            self._function_nodes[module.path] = {
                function_id: function
                for function in walk_syntax(module.tree.root_node, _FUNCTIONS, module.tree.language)
                if (function_id := walker.symbol_of(function)) is not None
            }
        found = self._function_nodes[module.path].get(symbol)
        return (module, found) if found is not None else None

    def _decl_node(self, m: Module, name: str) -> Any:
        """The function that a file declares at its top by this name."""
        if name in m.installed_values:
            return m.installed_values[name]
        if m.path not in self._declared:
            found = self._declared[m.path] = {}
            for child in m.tree.root_node.children:
                d = child.child_by_field_name("declaration") if child.type == "export_statement" else child
                if d is None:
                    continue
                named = d.named_children if d.type in ("lexical_declaration", "variable_declaration") else [d]
                for one in named:
                    if one.type in ("function_declaration", "generator_function_declaration", "variable_declarator"):
                        found.setdefault(_text(one.child_by_field_name("name")), one)
        declared = self._declared[m.path].get(name)
        if declared is None or declared.type != "variable_declarator":
            return declared
        fn = _unwrap(declared.child_by_field_name("value"))
        return fn if fn is not None and fn.type in _FUNCTIONS else None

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
            for info in (side for c in m.classes.values() for side in (c, c.itself) if side is not None):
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
                    self._tables.pop(path, None)
                    info.methods[name] = node.id

    def relative(self, path: str) -> str:
        """A graph path or symbol id as it appears in a repository-relative note."""
        return path.removeprefix(self.mount)

    def run(self, files: set[str] | None = None, *, constructors: Mapping[str, str | None] | None = None) -> int:
        if self._real_paths:
            raise ValueError("a review graph is read-only")
        self._add_typed_members(files)
        self.requests.names.files = files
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
            self._through(w)
        added += self._link_module_values()
        added += self._link_assigned_parameters(files is not None)
        added += self._link_commonjs_receivers(files)
        self._link_constructors(constructors)
        link_given_bases(self.graph, self.bases_given, files)
        for class_id, places in self.own_built.items():
            if (node := self.graph.get_node(class_id)) is not None:
                node.metadata = {**(node.metadata or {}), BUILT: [line for line, _ in sorted(places)]}
        link_dispatch(self.graph)
        again = self.given.finish()
        asking = self.asked_again = self.requests.asking_again(files)
        for path in sorted(asking):
            if (m := self.module(path)) is not None:
                self._through(self._walk(m))
        asked = {path: [[*question, answer] for question, answer in sorted(those.items())] for path, those in self._asked.items()}
        bases = {path: sorted(map(list, given)) for path, given in self.bases_given.items()}
        notes = {**self.requests.notes(), LOADS: self.loads.found, GIVEN: self.given.found, ASKED_OF_SETTINGS: asked, BASES_GIVEN: bases}
        place_requests(self.graph, files, self.requests.found, notes)
        if asking:
            put_requests(self.graph, asking, self.requests.found)
        for path, keys in [*((path, ASKED_ANEW) for path in again), *((path, OF_REQUESTS) for path in asking)]:
            for node in self.nodes_by_file[path]:
                if node.kind == NodeKind.FILE:
                    put_notes(node, {key: notes[key].get(path) for key in keys})
        self.sends.finish(files)  # its notes stand behind these, as in a build from nothing
        self._publish_external_fields()
        return added

    def commonjs_receiver_bodies(self, module: Module) -> dict[str, Node]:
        """Function bodies installed on a JavaScript CommonJS export object."""
        if module.commonjs_receiver_bodies is None:
            bodies: dict[str, Node] = {}
            if not module.has_esm and commonjs_receiver_source(module.source, module.typed):
                walker = _Walker(self, module)
                for node in self.nodes_by_file.get(module.path, ()):
                    metadata = node.metadata or {}
                    if any(row[2] for row in metadata.get(MEMBER_INSTALLATIONS, ())):
                        symbol = member_body(node) or node.id
                        if (definition := self.installed_body(module, symbol)) is not None:
                            bodies[symbol] = definition
                members = self.indexed_commonjs_members(module) | self.commonjs_exports(module).members
                for value in members.values():
                    if value.type in _FUNCTIONS:
                        definition = value
                    elif value.type in _READS and self.scope_of(module, value) is None:
                        definition = self._decl_node(module, _text(value))
                    else:
                        continue
                    if definition is not None and (symbol := walker.symbol_of(definition)) is not None:
                        bodies[symbol] = definition
            module.commonjs_receiver_bodies = bodies
        return module.commonjs_receiver_bodies

    def _link_commonjs_receivers(self, files: set[str] | None) -> int:
        """Add receiver targets proved by local calls of exported functions."""
        calls = self.graph.get_edges(EdgeType.CALLS)
        sites: dict[str, dict[tuple[int, ...], list[tuple[str, bool]]]] = defaultdict(lambda: defaultdict(list))
        stale, surviving = [], []
        for edge in calls:
            parts = each_call(edge)
            if files is not None:
                ordinary = [call for call in parts if not call.metadata.get("commonjs_receiver")]
                if len(ordinary) != len(parts):
                    stale.append(edge)
                    surviving.extend(ordinary)
            target = self.graph.get_node(edge.target_id)
            if target is None or target.kind not in (NodeKind.FUNCTION, NodeKind.METHOD) or not is_ts(target):
                continue
            if target.file_path in self.no_commonjs_receiver:
                continue
            body = self._body_of_call(edge.target_id)
            target_module = self.module(target.file_path)
            if target_module is None or body not in self.commonjs_receiver_bodies(target_module):
                continue
            for call in parts:
                if call.metadata.get("commonjs_receiver") or call.metadata.get("call_kind") not in ("call", "possible"):
                    continue
                if coords := call.metadata.get("call_at"):
                    sites[edge.source_id.partition(":")[0]][tuple(coords)].append((body, call.confidence > MAY_RUN))
        if stale:
            self.graph.remove_edges(stale)
        for edge in surviving:
            self.graph.add_edge(edge)

        invocations: dict[str, list[tuple[_Walker, Node | None, Node | None, bool]]] = defaultdict(list)
        for path, places in sites.items():
            if (m := self.module(path)) is None:
                continue
            walker = _Walker(self, m)
            for call in walk_syntax(m.tree.root_node, {"call_expression"}, m.tree.language):
                named = _unwrap(walker.callee(call))
                if named is None:
                    continue
                taken = _taken(named)
                receiver = taken[0] if taken is not None else None
                for body, sure in places.get(tuple(walker.place(call, named).get("call_at", ())), ()):
                    invocations[body].append((walker, named, receiver, sure))
                if taken is not None and taken[1] in ("call", "apply") and receiver is not None:
                    argument = next(iter(_arguments(call)), None)
                    for body, sure in places.get(tuple(walker.place(call, receiver).get("call_at", ())), ()):
                        invocations[body].append((walker, None, argument, sure))

        additions: dict[tuple[str, tuple[int, ...], str], Edge] = {}
        for symbol, uses in invocations.items():
            body = self.graph.get_node(symbol)
            if body is None or (module := self.module(body.file_path)) is None or module.typed:
                continue
            definition = self.commonjs_receiver_bodies(module).get(symbol)
            if definition is None or (block := definition.child_by_field_name("body")) is None:
                continue
            walker = _Walker(self, module)
            for call in walk_syntax(block, {"call_expression"}, module.tree.language):
                named = _unwrap(walker.callee(call))
                taken = _taken(named) if named is not None else None
                if taken is None or taken[0] is None or taken[0].type != "this" or _whose_this(taken[0])[0] != definition:
                    continue
                prop = taken[1]
                targets: set[str | None] = set()
                for caller, at, receiver, sure in uses:
                    value = self.own_commonjs_read(caller.m, at, receiver_member=prop) if at is not None and receiver is not None else None
                    if value is None and receiver is not None:
                        value = caller.member_ty(caller.infer_there(receiver), prop)
                    options = _options(value)
                    targets.update(_run_by_a_call(option) if option[0] != "function" else option[1] for option in options)
                    if not sure or not options:
                        targets.add(None)
                place = walker.place(call, named)
                caller_id = walker.symbol_of(_function_around(call)) or symbol
                certain = len(targets) == 1
                coords = tuple(place.get("call_at") or ())
                for target_id in sorted(target for target in targets if target is not None and target != caller_id):
                    metadata = {
                        **place, "resolution_tier": "receiver_method", "call_kind": "call" if certain else "possible",
                        "language": "typescript", "commonjs_receiver": True,
                    }
                    key = caller_id, coords, self._body_of_call(target_id)
                    additions.setdefault(key, Edge(caller_id, target_id, EdgeType.CALLS, confidence=0.8 if certain else MAY_RUN, metadata=metadata))
        if not additions:
            return 0
        owners = {source for source, _, _ in additions}
        for edge in calls:
            if edge.source_id not in owners:
                continue
            for call in each_call(edge):
                if not call.metadata.get("commonjs_receiver"):
                    # The old link also serves callers outside the indexed project.
                    coords = tuple(call.metadata.get("call_at") or ())
                    additions.pop((call.source_id, coords, self._body_of_call(call.target_id)), None)
        for edge in additions.values():
            self.graph.add_edge(edge)
        return len(additions)

    def _body_of_call(self, symbol: str) -> str:
        target = self.graph.get_node(symbol)
        return (member_body(target) or symbol) if target is not None else symbol

    def _publish_external_fields(self) -> None:
        """Keep a field from a plain literal only while a result read cites its declaration."""
        candidates = self._old_external_fields | self._external_fields.keys()
        if not candidates:
            return
        used = {edge.target_id for edge in self.graph.get_edges(EdgeType.READS) if edge.target_id in candidates}
        for field_id in sorted(used & self._external_fields.keys()):
            self.graph.add_node(self._external_fields[field_id])
        if stale := self._old_external_fields - used:
            self.graph.remove_nodes(stale)
            self.graph.remove_edges_for_targets(stale)

    def _link_assigned_parameters(self, incremental: bool) -> int:
        """Resolve `let f = first; function set(g) { f = g }` from the live call sites of `set`."""
        setters: dict[str, set[tuple[int, str]]] = defaultdict(set)
        for node in self.graph.iter_nodes():
            places = (node.metadata or {}).get(MUTABLE_FUNCTION_PARAMETERS)
            if not places or (m := self.module(node.file_path)) is None:
                continue
            walker = _Walker(self, m)
            for start, end in places:
                value = m.tree.root_node.descendant_for_byte_range(start, end)
                scope = self.scope_of(m, value) if value is not None else None
                if scope is None or (setter := walker.symbol_of(scope)) is None:
                    continue
                for index, parameter in enumerate(_parameters(scope)):
                    if _text(parameter.child_by_field_name("pattern") or parameter) == _text(value):
                        setters[setter].add((index, node.id))
        if not setters and not incremental:
            return 0

        call_edges = self.graph.get_edges(EdgeType.CALLS)
        if incremental and (stale := [edge for edge in call_edges if (edge.metadata or {}).get("assigned_parameter")]):
            self.graph.remove_edges(stale)
        if not setters:
            return 0

        binding_ids = {binding for args in setters.values() for _, binding in args}
        reads: list[Edge] = []
        sites: dict[str, dict[tuple[int, ...], set[tuple[int, str]]]] = defaultdict(lambda: defaultdict(set))
        for edge in call_edges:
            if edge.target_id in binding_ids and edge.confidence > MAY_RUN and (edge.metadata or {}).get("call_kind") == "call":
                reads.append(edge)
            if edge.target_id not in setters or edge.confidence <= MAY_RUN or (edge.metadata or {}).get("call_kind") != "call":
                continue
            coords = (edge.metadata or {}).get("call_at")
            if coords:
                sites[edge.source_id.partition(":")[0]][tuple(coords)].update(setters[edge.target_id])
        targets = self._assigned_arguments(sites)
        added = 0
        for read in reads:
            for target in sorted(targets.get(read.target_id, ())):
                if target in (read.target_id, read.source_id):
                    continue
                metadata = {**(read.metadata or {}), "resolution_tier": "receiver_method",
                            "call_kind": "possible", "assigned_parameter": True}
                self.graph.add_edge(Edge(read.source_id, target, EdgeType.CALLS, confidence=MAY_RUN, metadata=metadata))
                added += 1
        return added

    def _assigned_arguments(self, sites: dict[str, dict[tuple[int, ...], set[tuple[int, str]]]]) -> dict[str, set[str]]:
        targets: dict[str, set[str]] = defaultdict(set)
        for path, places in sites.items():
            if (m := self.module(path)) is None:
                continue
            walker = _Walker(self, m)
            for call in walk_syntax(m.tree.root_node, {"call_expression"}, m.tree.language):
                callee = walker.callee(call)
                if callee is None:
                    continue
                wanted = places.get(tuple(walker.place(call, _unwrap(callee)).get("call_at", ())))
                if not wanted:
                    continue
                arguments = _arguments(call)
                for index, binding in wanted:
                    if index >= len(arguments) or any(arg.type == "spread_element" for arg in arguments[:index + 1]):
                        continue
                    for mod, definition in walker.given_functions(_unwrap(arguments[index])):
                        if definition is not None and (target := _Walker(self, mod).symbol_of(definition)) is not None:
                            targets[binding].add(target)
        return targets

    @overload
    def of_settings(self, path: str, question: Literal["package", "commonjsDefault"], text: str) -> bool: ...

    @overload
    def of_settings(self, path: str, question: Literal["places", "sources", "folders"], text: str) -> list[str]: ...

    def of_settings(self, path: str, question: str, text: str) -> bool | list[str]:
        """An answer of the project's settings about a text in the file that is walked: noted, for an update to ask again."""
        answer = self.resolver.of_settings(question, text, self.relative(path))
        self._asked.setdefault(path, {})[question, text] = answer
        return answer

    def walker(self, m: Module) -> _Walker:
        return _Walker(self, m)

    def _walk(self, m: Module) -> _Walker:
        sends = self.sends
        if m.path in self.walked:  # an update can come here twice, each time for something else: what the file sends is noted once
            self.sends = Sends(self)
        self.walked.add(m.path)
        self.given.walked.add(m.path)
        walker = _Walker(self, m)
        walker.run()
        self.sends = sends
        return walker

    def _through(self, walker: _Walker) -> None:
        """A file is walked: what was found out inside it goes, for that of all files together is most of what this step holds. Another file seldom
        asks for it again; what one asks for is found out again, and stays. Only what a variable was found to hold stays from the start: that is
        little, and one who asks for it stands deeper in the calls than its own file did, where it could not be found out again."""
        path = walker.m.path
        for held in (self._checks, self._marks, self._bound, self._blocks):
            held.pop(path, None)
        if found := {key: flow for key, flow in self._flows.pop(path, {}).items() if flow.done}:
            self._flows[path] = found
        walker.rest()

    def let_go(self) -> None:
        """The step is over: the files, their classes and what was found out about them name one another, so each parsed file would stay until
        Python's next collection of everything, which a build puts off (:mod:`pipeline.build_memory`)."""
        modules = [m for m in self.modules.values() if m is not None]
        classes = [c for m in modules for c in (*m.classes.values(), *m.class_infos.values(), *m.descriptions.values()) if c is not None]
        for c in chain(classes, self._shapes.values(), self._applied.values(), self._on_base.values(), self._with_defaults.values()):
            for side in (c, c.itself):
                if side is not None:
                    side.ways.clear()
            c.itself = None
        for stands in list(self.stand_in_types):
            stands.types.clear()
        for m in modules:
            for held in (m.classes, m.class_infos, m.descriptions, m.bound, m.installed_receivers, m.installed_bases):
                held.clear()
        self._callable_walkers.clear()

    def walk_again(self, path: str) -> None:
        """A file that this update leaves as it is, for what it gives to functions (:mod:`pipeline.languages.ts_given`). Its links are in
        the graph already."""
        m = self.module(path)
        if m is not None:
            self.given.exported(w := self._walk(m))
            self._through(w)

    def _built(self, key: tuple[str, str]) -> list[_Use]:
        """What the value of a module-level name is made with. The graph keeps that for symbols only, so a file that an
        update leaves as it is gets walked for its other names; its own links are in the graph already."""
        m = self.module(key[0]) if key[0] not in self.walked else None
        if m is not None:
            reads, given, used = self.reads, self.given, self.used
            self.reads, self.given, self.used = defaultdict(list), Given(self), []
            self._through(self._walk(m))
            self.reads, self.given, self.used = reads, given, used
        return self.built.get(key, [])

    def _link_module_values(self) -> int:
        """``const api = make()`` runs when the module loads, so the file calls ``make``. The value depends on ``make``
        all the same, and who reads ``api`` on the value: REFERENCES links api -> make (``built_by``) and user -> api.
        A name with no symbol, or one whose only symbol comes from a later export clause, does not hide what makes it."""
        found: list[Edge] = []

        def link(user: str, used: dict[str, float], places: list[_Place], *, by_another: bool = False, **more: Any) -> None:
            """One link to each symbol, with all the places of one name but those where the user calls it: a call has a link of its own.
            *by_another*: the places name something that is made with the symbol, so there is none where the user calls it, too."""
            for symbol, sure in used.items():
                calls = self.called.get((user, symbol))
                here = places if not calls else [] if by_another else [place for place in places if places_of(place)[0] not in calls]
                if user != symbol and here:
                    each = in_order(at for place in here for at in places_of(place)) if len(here) > 1 else []
                    metadata = {"language": "typescript", **here[0], **more, **({"places": each} if len(each) > 1 else {})}
                    metadata |= {"by_another": True} if by_another else {}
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
                    others = {s: c for s, c in symbols.items() if s not in self.constants}
                    link(constant, others, places, by_another=not isinstance(name, str), built_by=True)
                    if not self.late_exports.isdisjoint(symbols):
                        link(constant, self._symbols(name, sure, through_late_exports=True), places, by_another=True, built_by=True)
        for place, user, constant, sure in self.used:
            link(user, {constant: sure}, [place])
        for (user, key), reads in self.reads.items():
            constant = self.constant(key)
            if used := {constant: 1.0} if constant is not None else self._symbols(key, 1.0, through_late_exports=True):
                places = [_Place(call_line=read[1][0] + 1, call_at=_at(read)) for read in reads]
                link(user, used, places, **({} if constant is not None else {"by_another": True, "built_by": True}))
                if constant in self.late_exports:
                    link(user, self._symbols(key, 1.0, through_late_exports=True), places, by_another=True, built_by=True)
        for e in found:
            self.graph.add_edge(e)
        return len(found)

    def constant(self, key: tuple[str, str]) -> str | None:
        """The Constant node of a module-level (file, name), if it has one."""
        m = self.module(key[0])
        node_id = m.decls.get(key[1]) if m is not None else None
        return node_id if node_id in self.constants else None

    def _made_with(self, key: tuple[str, str], *, through_late_exports: bool) -> dict[str, float]:
        """The symbols that make a value, looking through names without symbols and, when requested, symbols made solely by a later export clause."""
        seen = {key}
        pending = [(used, sure) for used, sure, _ in reversed(self._built(key))]
        out: dict[str, float] = {}
        while pending:
            used, sure = pending.pop()
            if isinstance(used, str):
                out[used] = max(sure, out.get(used, 0.0))
            elif (constant := self._value_symbol(used, through_late_exports)) is not None:
                out[constant] = 1.0
            elif used not in seen:
                seen.add(used)
                pending.extend((name, strength) for name, strength, _ in reversed(self._built(used)))
        return out

    def _value_symbol(self, key: tuple[str, str], through_late_exports: bool) -> str | None:
        constant = self.constant(key)
        return None if through_late_exports and constant in self.late_exports else constant

    def _symbols(self, used: str | tuple[str, str], sure: float, *, through_late_exports: bool = False) -> dict[str, float]:
        """A symbol that a value uses, or the symbols that make it through aliases."""
        if isinstance(used, str):
            return {used: sure}
        if (constant := self._value_symbol(used, through_late_exports)) is not None:
            return {constant: 1.0}
        key = used, through_late_exports
        if key not in self.behind:
            self.behind[key] = self._made_with(used, through_late_exports=through_late_exports)
        return self.behind[key]

    def kind_of(self, method: str) -> tuple[bool, str | None]:
        """Whether a method is called on its class and not on an object of it, and ``get`` or ``set`` for one that runs without a call."""
        node = self.graph.get_node(method)
        metadata = (node.metadata if node is not None else None) or {}
        return bool(metadata.get("is_static")), metadata.get("accessor")

    def _link_constructors(self, constructors: Mapping[str, str | None] | None) -> None:
        """A class that is constructed runs its own constructor or the nearest base's: one ``constructor_init`` link
        from the class to it, as for Python's ``__init__`` (pipeline/call_tracer.py). Derived again from every
        construction in the graph, since the last one may be gone from a file that is not the class's."""
        classes, links = _constructions(self.graph)
        self.graph.remove_edges(links)
        for class_id in sorted(classes):
            if constructors is not None and class_id in constructors:
                target = constructors[class_id]
            else:
                c = self.class_of(class_id)
                found = self.method_of(c, "constructor") if c is not None else None
                target = found[1] if found is not None else None
            if target is not None:
                metadata = {"resolution_tier": "constructor_init", "call_kind": "constructor", "language": "typescript"}
                self.graph.add_edge(Edge(source_id=class_id, target_id=target, type=EdgeType.CALLS, metadata=metadata))

    def symbols_of(self, m: Module) -> _Symbols:
        """What the walkers of a file ask about its symbols. There is one for each value that a function gives back, so it is made once."""
        if m.path not in self._tables:
            nodes, source = self.nodes_by_file.get(m.path, ()), m.source if m.code is None else m.code.file
            spans = [n for n in nodes if n.kind in _SPAN_KINDS]
            self._tables[m.path] = _Symbols(
                lines=None if source.isascii() else source.split(b"\n"),
                spans=[  # these function bodies have their own AST owner; their line can also hold code outside them
                    (n.start_line, n.end_line or n.start_line, n.id) for n in spans
                    if n.start_line and not {"handed", ASSIGNED_FUNCTION_AT, MUTABLE_FUNCTION_AT}.intersection(n.metadata or {})
                ],
                around={},
                kinds={n.id: n.kind for n in nodes},
                functions_at={
                    (n.start_line, n.name): n.id for n in spans if n.kind != NodeKind.CLASS and not (n.metadata or {}).get("member")
                },
            )
        return self._tables[m.path]

    def symbol_at(self, m: Module, line: int) -> str | None:
        """The innermost symbol around a line, or the first of those that are as long."""
        symbols = self.symbols_of(m)
        if symbols.spans and not symbols.around:  # the longest first, and what stands in it is written over it
            for first, last, symbol in sorted(symbols.spans, key=lambda span: span[1] - span[0])[::-1]:
                symbols.around.update(dict.fromkeys(range(first, last + 1), symbol))
        return symbols.around.get(line)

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
        found = self.nodes_of_classes(m).get(node_id)
        return found if found is None or isinstance(found, ClassInfo) else self.class_info(m, found)

    def nodes_of_classes(self, m: Module) -> dict[str, Any]:
        if m.path not in self._class_nodes:
            self._class_nodes[m.path] = self.class_nodes(m)
        return self._class_nodes[m.path]

    @staticmethod
    def class_nodes(m: Module) -> dict[str, Any]:
        """The class of each symbol; of one inside a function its place, the first of its name on that line."""
        found: dict[str, Any] = {}
        stack = [m.tree.root_node]
        while stack:
            node = stack.pop()
            if node.type in _CLASSES and (nid := _nested_id(m, node)) is not None:
                found.setdefault(nid, node)
            stack += reversed(node.named_children)
        return found | {info.node_id: info for info in m.classes.values() if info.node_id is not None}


def _nested_id(m: Module, value: Any) -> str | None:
    """The symbol of a class of that name on that line, for one inside a function. One that is written as a value is known by its place."""
    written = m.class_values.get((value.start_point.row + 1, value.start_point.column))
    if written is not None or value.type == "class":
        return written
    named = _declaration(value)
    found = m.nested.get((named.start_point[0] + 1, _text(named.child_by_field_name("name"))))
    return found if found is not None and found.endswith(f":{NodeKind.CLASS}") else None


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


@lru_cache(maxsize=_MAX_KEPT)  # a signature is asked for them at every call of it
def _parameters(function: Any) -> list[Any]:
    return _all_parameters(function)


@lru_cache(maxsize=_MAX_KEPT)  # each is asked again for every use of a type, and goes up through all that is around it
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


def _bound_of(parameter: Any, ref: Any) -> Any:
    """What a type parameter of a function extends, for a name inside that function: ``x: T`` with ``T extends Store``. None for
    what the function returns, which each call decides, and for the parameter of a class, which each object does."""
    function = parameter.parent.parent
    returns = function.child_by_field_name("return_type")
    constraint = parameter.child_by_field_name("constraint")
    if function.type not in _FUNCTIONS or constraint is None:
        return None
    if returns is not None and returns.start_byte <= ref.start_byte < returns.end_byte:
        return None
    return next(iter(constraint.named_children), None)


def _both_ends(node: Any) -> list[Any]:
    """``A`` and ``B`` of ``X extends Y ? A : B``, and those of a condition that stands in their place."""
    if node is None or node.type != "conditional_type":
        return [node]
    return [end for part in ("consequence", "alternative") for end in _both_ends(node.child_by_field_name(part))]


def _is_one(ways: list[list[ClassInfo]], name: str) -> bool:
    """Whether a member can only be one: there is one way to it, or each leads to the same method, as in ``Shelf<Box> & Shelf<Crate>``."""
    methods = {way[-1].methods.get(name) for way in ways}
    return len(ways) <= 1 or (len(methods) == 1 and None not in methods)


def _keys_of(literal: Any) -> list[str]:
    """The names that an object literal writes itself."""
    keys = (p.child_by_field_name("key") or p.child_by_field_name("name") or p for p in literal.named_children if p.type in _WRITTEN_KEYS)
    return [name for name in map(member_key, keys) if not name.startswith("[")]


def _in_all(answers: list[tuple[bool | None, bool]]) -> bool | None:
    """Whether each of some types has a member, where it is known of each one, and which of them are only one end of a condition: None where these do not
    say the same."""
    if (False, False) in answers:
        return False
    said = {answer for answer, _ in answers}
    return said.pop() if len(said) == 1 else None


def _literal(node: Any) -> str | None:
    """What a literal type says, however a text is quoted; None for what can be written in another way, too, ``0x10`` and ``"it\\'s"``, and for a
    type that is no literal."""
    if node is None or node.type != "literal_type":
        return None
    said, text = _fixed_text(node.named_children[0]) if node.named_children else None, _text(node)
    if said is not None:
        return f"'{said}'" if "\\" not in text else None
    return text if text in ("true", "false", *_NO_VALUE) or re.fullmatch(r"0|[1-9]\d{0,14}", text) else None


def _is_no_value(node: Any) -> bool:
    return node is not None and node.type in ("literal_type", "predefined_type") and _text(node) in _NO_VALUE


def _is_of_the_form(template: Any, name: str) -> bool | None:
    """Whether a name is one of ``on${string}``, or of ``on${infer Name}``; None for one with another type in it."""
    pattern = ""
    for part in template.named_children:
        if part.type == "template_type" and re.fullmatch(r"\$\{\s*(?:string|infer\s+[\w$]+)\s*\}", _text(part)):
            pattern += ".*"
        elif part.type == "string_fragment":
            pattern += re.escape(_text(part))
        else:
            return None
    return re.fullmatch(pattern, name, re.DOTALL) is not None


def _inferred(pattern: Any) -> list[str]:
    """The names after ``infer`` in a type."""
    found, stack = [], [pattern] if pattern is not None else []
    while stack:
        node = stack.pop()
        if node.type == "infer_type":
            found.append(_text(node.named_children[0]))
        stack += reversed(node.named_children)
    return found


def _type_arguments(ann: Any) -> list[Any]:
    args = ann.child_by_field_name("type_arguments")
    return [a for a in args.named_children if a.type != "comment"] if args is not None else []


@dataclass(eq=False)
class _Stands:
    """The types that stand for a type parameter."""

    types: dict[tuple[Any, ...], _Type] = field(default_factory=dict)


@dataclass(eq=False)
class _Given:
    """What stands for the type parameters of an alias, and for the names after ``infer``."""

    names: dict[str, _Stands]


@dataclass(eq=False)
class _Known:
    """Stands where a type is written, for one that is known already: what a call gives a type parameter."""

    ty: Any
    type: str = "known"


_Type = tuple[Module, Any, _Given | None]  # a type as it is written, in which module, and what stands for the names in it
_Without = tuple[tuple[str, _Type], ...]  # ``Omit`` or ``Pick``, and the names that it is given
_On = tuple["ClassInfo", "ClassInfo"]  # of a method that is called: the class that has it, and the one it is called on


def _known(m: Module, stands: dict[str, Any]) -> _Given:
    return _Given({name: _Stands({(name,): (m, _Known(ty), None)}) for name, ty in stands.items()})


def _place(ty: _Type) -> tuple[Any, ...]:
    m, node, given = ty
    if isinstance(node, _Known):
        return (node,)
    return (m.path, node.start_byte, node.end_byte, node.type, given) if node is not None else ()


class _Ends:
    """Every type that some types can turn out to be, as they are written: the members of ``A | B``, both ends of
    ``X extends Y ? A : B``, and what an alias or a type parameter stands for. One that nobody can read is ``None``.

    An alias is entered once, however often and wherever it is named. What stands for its parameters is collected, and whoever read
    one is told of each type that comes later. So a type that names itself in thirty branches costs thirty steps, not all the ways
    through them, and what it adds to itself is nothing new."""

    def __init__(self, tracer: TsCallTracer, types: list[_Type], *, apart: bool = False, names: bool = False, left: frozenset[str] = frozenset()) -> None:
        """*apart*: ``Omit<A, K>`` and ``Pick<A, K>`` are ends, not the ``A`` in them, and so is ``undefined``. *left*: more aliases of the library that are
        ends. *names*: ``X extends Y ? A : B`` is one, and an alias is entered for each place that names it: ``Keys<A> | Keys<B>`` are the names of A and
        those of B, not those of ``A | B``."""
        self.tracer = tracer
        self.apart, self.names, self.left = apart, names, left | {"Omit", "Pick"} if apart else left
        self.found: list[_Type] = []
        self.is_open: list[bool] = []  # of each: only one end of a condition, or of a type parameter what it extends
        self._open_now, self._there_now = False, False
        self.seen: set[tuple[Any, ...]] = set()
        self.entered: dict[tuple[Any, ...], _Given] = {}
        self.uses: Counter[tuple[str, int]] = Counter()
        # who reads a type parameter: they are told of each type that is found later, too; and how it was come to, see `later`
        self.readers: dict[_Stands, list[tuple[Callable[[_Type], None], bool, bool]]] = defaultdict(list)
        self.work: deque[tuple[Callable[[_Type], None], _Type, bool, bool]] = deque((self.follow, ty, False, False) for ty in types)
        while self.work:
            read, ty, self._open_now, self._there_now = self.work.popleft()
            read(ty)
        self.readers.clear()  # they hold this, and with it the tracer and every parsed file

    def later(self, read: Callable[[_Type], None], ty: _Type, *, is_open: bool = False, is_there: bool = False) -> None:
        """*is_there*: behind ``NonNullable``, which takes ``undefined`` and ``null`` out."""
        self.work.append((read, ty, self._open_now or is_open, self._there_now or is_there))

    def follow(self, ty: _Type) -> None:
        if (place := _place(ty)) in self.seen:
            return
        self.seen.add(place)
        m, node, given = ty
        inner = self.inside(m, node) if node is not None else None
        if node is not None and node.type == "conditional_type" and not self.names:
            self.condition(m, node, given)
        elif inner is not None and node is not None:
            is_there = node.type == "generic_type" and self.tracer.library_type(m, node)[0] == "NonNullable"
            for c in inner:
                self.later(self.follow, (m, c, given), is_there=is_there)
        elif node is None or not (node.type in _TYPE_NAMES or node.type == "generic_type") or not self.named(m, node, given):
            self.found.append(ty)
            self.is_open.append(self._open_now)

    def inside(self, m: Module, node: Any) -> list[Any] | None:
        """The types a type is one of, without a look at what its names stand for; None for one that is itself an end."""
        if node.type in ("type_annotation", "parenthesized_type", "readonly_type"):
            return [next((c for c in node.named_children if c.type != "comment"), None)]
        if node.type == "union_type":
            return [c for c in node.named_children if c.type != "comment"]
        if node.type in ("literal_type", "predefined_type") and _text(node) in (_NO_VALUE if not self.apart or self._there_now else ("never",)):
            return []
        if node.type == "generic_type":
            name, args = self.tracer.library_type(m, node)
            return args[:1] if args and name in builtin.SAME_MEMBERS and name not in self.left else None
        return None

    def named(self, m: Module, node: Any, given: _Given | None) -> bool:
        """Goes on with what a name stands for; False where it is an end: a class, an interface, or nothing that is known."""
        ref = node.child_by_field_name("name") if node.type == "generic_type" else node
        if given is not None and _text(ref) in given.names:
            self.read(given.names[_text(ref)], self.follow)
            return True
        if (parameter := _type_parameter(ref)) is not None:
            self.later(self.follow, (m, _bound_of(parameter, ref), given), is_open=True)
            return True
        if self.tracer.is_shadowed(ref):
            return False
        alias = self.tracer.alias(m, ref) if self.apart or self.tracer.class_named(m, ref) is None else None
        if alias is None or (self.tracer.class_named(m, ref) is not None and not self.tracer.leaves_some_out(*alias[:2])):
            return False
        at, value, parameters = alias
        place = (at.path, value.start_byte)
        key = (*place, *_place((m, node, given))) if self.names and parameters else place
        if (inside := self.entered.get(key)) is None:
            self.uses[place] += 1
            if self.uses[place] > _MAX_USES:
                return False
            inside = self.entered[key] = _Given({_text(p.child_by_field_name("name")): _Stands() for p in parameters})
            self.later(self.follow, (at, value, inside))
        for parameter, ty in zip(parameters, self.tracer.arguments(m, node, given, at, parameters, inside), strict=True):
            self.give(inside.names[_text(parameter.child_by_field_name("name"))], ty)
        return True

    def condition(self, m: Module, node: Any, given: _Given | None) -> None:
        """Both ends of ``X extends Y ? A : B``. In ``A`` the names that ``Y`` infers stand for what is written in their place in ``X``:
        ``U`` of ``T extends Box<infer U> ? U : never``."""
        pattern, inside = node.child_by_field_name("right"), given
        if names := _inferred(pattern):
            inside = _Given({**(given.names if given is not None else {}), **{name: _Stands() for name in names}})
            self.match((m, node.child_by_field_name("left"), given), (m, pattern, inside))
        self.later(self.follow, (m, node.child_by_field_name("consequence"), inside), is_open=True)
        self.later(self.follow, (m, node.child_by_field_name("alternative"), given), is_open=True)

    def match(self, ty: _Type, pattern: _Type) -> None:
        """Gives the names that a pattern infers what a type has in their place. Nobody knows it for a type of another form."""
        (m, node, given), (at, form, inside) = ty, pattern
        node, form = _plain_type(node), _plain_type(form)
        if (
            inside is None
            or not (names := _inferred(form))
            or (tried := (_place((m, node, given)), _place((at, form, inside)))) in self.seen
        ):
            return
        self.seen.add(tried)
        if form.type == "infer_type":
            self.give(inside.names[names[0]], (m, node, given))
        elif node is not None and node.type in _TYPE_NAMES and given is not None and _text(node) in given.names:
            self.read(given.names[_text(node)], lambda other: self.match(other, pattern))
        elif (parts := self.in_same_places(m, node, at, form)) is not None:
            for part, of_form in parts:
                self.match((m, part, given), (at, of_form, inside))
        else:
            for name in names:
                self.give(inside.names[name], (m, None, None))

    def in_same_places(self, m: Module, node: Any, at: Module, form: Any) -> list[tuple[Any, Any]] | None:
        """The arguments or elements of two types of one form: ``A[]`` and ``Array<B>``, ``Box<A>`` and ``Box<B>``, ``[A, B]`` twice."""
        (how, inner), (as_form, of_form) = self.tracer.holds(m, node), self.tracer.holds(at, form)
        if how and how == as_form != "map":
            return [(inner, of_form)]
        if node is None or node.type != form.type or node.type not in ("generic_type", "tuple_type"):
            return None
        if node.type == "tuple_type":
            ours, theirs = ([c for c in t.named_children if c.type != "comment"] for t in (node, form))
        elif self.tracer.same_name(m, node.child_by_field_name("name"), at, form.child_by_field_name("name")):
            ours, theirs = _type_arguments(node), _type_arguments(form)
        else:
            return None
        return list(zip_longest(ours[: len(theirs)], theirs))

    def give(self, stands: _Stands, ty: _Type) -> None:
        if self.tracer.put_in(stands, ty):
            self.work.extend((read, ty, self._open_now or is_open, self._there_now or is_there) for read, is_open, is_there in self.readers.get(stands, ()))

    def read(self, stands: _Stands, reader: Callable[[_Type], None]) -> None:
        is_several = self.names and len(stands.types) > 1  # it was read for several places at once: each of them has one of these
        self.readers[stands].append((reader, self._open_now or is_several, self._there_now))
        for ty in stands.types.values():
            self.later(reader, ty, is_open=is_several)


def _ident(b: tuple) -> tuple:
    return b if b[0] == "package" else ("ns", b[1].path) if b[0] == "ns" else (b[0], b[1].path, *b[2:])


def _then(value: tuple, step: str) -> tuple:
    """What a package gives, one step on: ``create``, then ``create()``, then ``create().get``."""
    _, specifier, way, *around = value
    if around or way == _FURTHER:
        return ("package", specifier, _FURTHER)
    return ("package", specifier, way + step if step == "()" else step if way == "*" else f"{way}.{step}")


def _in_one_way(options: list[Any]) -> list[Any]:
    """The values that a next step is taken from. Several of one package are one there, somewhere in it: each step from each of them would be
    another way, and after ``if (o.name) q = q.where(o.name)`` and twenty more such lines there would be a million."""
    ways: dict[str, list[Any]] = defaultdict(list)
    for option in options:
        if option[0] == "package":
            ways[option[1]].append(option)
    several = {package for package, each in ways.items() if len(each) > 1}
    kept = [option for option in options if option[0] != "package" or option[1] not in several]
    return kept + [("package", package, _FURTHER) for package in ways if package in several]


class _EachWay:
    """Changes each value of a package in a type; what has none stays the same object. A type is shared by all that hold it, and is looked
    at once."""

    def __init__(self, change: Callable[[tuple], tuple]) -> None:
        self.change = change
        self.done: dict[int, tuple[Any, Any]] = {}  # with the type itself: an ``id`` means it for as long as it is there

    def __call__(self, ty: Any) -> Any:
        if not isinstance(ty, (tuple, dict)):
            return ty
        if (known := self.done.get(id(ty))) is None:
            known = self.done[id(ty)] = (ty, self._changed(ty))
        return known[1]

    def _changed(self, ty: Any) -> Any:
        if isinstance(ty, dict):
            members = {name: self(held) for name, held in ty.items()}
            return ty if all(members[name] is held for name, held in ty.items()) else members
        if ty[:1] == ("package",):
            return self.change(ty)
        held = ty[1] if ty[:1] == ("one of",) else ty
        parts = [self(part) for part in held]
        if all(new is old for new, old in zip(parts, held, strict=True)):
            return ty
        return tuple(parts) if held is ty else _agreed(parts)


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
    return member.start_point[0] + 1, member_key(key)


def _uses(member: Any) -> tuple[bool, ...]:
    """How code uses a name or member: False where it is read, True where it is written; ``a.size += 1`` does both."""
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


def _is_plain(m: Module) -> bool:
    """Whether a file is JavaScript, in which nothing says what a value may be."""
    return not m.typed


def _never_takes(function: Any, after: int) -> bool:
    """Whether a function has no parameter for what it is given after so many arguments."""
    params = _parameters(function)
    return len(params) <= after and not (params and _is_rest(params[-1]))


def _put_in(name: Any, around: Any) -> list[Any]:
    """What is put into a list where its name stands: ``list.push(a, b)``, ``list[0] = a``."""
    if around.child_by_field_name("object") != name:
        return []
    if around.type == "subscript_expression" and around.parent.type == "assignment_expression":
        return [around.parent.child_by_field_name("right")] if around.parent.child_by_field_name("left") == around else []
    given = builtin.ARRAY_ADDS.get(_text(around.child_by_field_name("property"))) if around.type == "member_expression" else None
    return _arguments(around.parent)[given] if given is not None and _is_called(around) else []


def _is_require(value: Any) -> bool:
    return value is not None and value.type == "call_expression" and _text(value.child_by_field_name("function")) == "require"


def _require_spec(value: Any) -> str:
    args = value.child_by_field_name("arguments")
    return next((text for a in args.named_children if (text := _fixed_text(a)) is not None), "") if args is not None else ""


def _taken(node: Node) -> tuple[Node | None, str] | None:
    """The object and the name of ``a.save`` and of ``a["save"]``; None for any other expression, also ``a[key]``."""
    if node.type == "member_expression":
        return node.child_by_field_name("object"), _text(node.child_by_field_name("property"))
    index = node.child_by_field_name("index") if node.type == "subscript_expression" else None
    if index is None or _fixed_text(index) is None:
        return None
    return node.child_by_field_name("object"), member_key(index)


def _pattern_key(key: Node | None) -> str | None:
    """The property an object binding names, when its spelling is known."""
    if key is None:
        return None
    if key.type in _TAKEN_NAMES or key.type in ("identifier", "number"):
        return member_key(key)
    value = key.named_child(0) if key.type == "computed_property_name" else key
    if value is None or value.type != "string" or any(child.type == "escape_sequence" for child in value.named_children):
        return None
    name = member_key(value)
    return name if name != _text(value) else None


def _fixed_text(node: Node) -> str | None:
    """The text of a string, also of one in backticks without ``${..}``; None for anything else."""
    if node.type not in ("string", "template_string") or any(c.type == "template_substitution" for c in node.children):
        return None
    return _text(node).strip("'\"`")


@lru_cache(maxsize=_MAX_KEPT)
def _types_declared_in(block: Any) -> frozenset[str]:
    """The names of the classes and types that stand directly in a block, or in a clause of a ``switch``."""
    clauses = [block] if block.type == "statement_block" else block.named_children
    declared = (
        child.child_by_field_name("declaration") if child.type == "export_statement" else child
        for clause in clauses for child in clause.named_children
    )
    return frozenset(_text(child.child_by_field_name("name")) for child in declared if child is not None and child.type in _TYPE_DECLARATIONS)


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


def _plain_type(ann: Any) -> Any:
    """``T`` of ``: T``, of ``(T)`` and of ``readonly T``."""
    while ann is not None and ann.type in ("type_annotation", "parenthesized_type", "readonly_type"):
        ann = next(iter(ann.named_children), None)
    return ann


def _overloads(m: Module, functions: list[Any]) -> list[tuple[Module, Any]]:
    """A function with overloads is seen through them; its own signature is hidden."""
    return [(m, f) for f in functions if f.type in ("method_signature", "function_signature")] or [(m, f) for f in functions]


def _arguments(call: Any) -> list[Any]:
    args = call.child_by_field_name("arguments")
    return [a for a in args.named_children if a.type != "comment"] if args is not None else []


def _stands_on(c: ClassInfo | None) -> Iterator[str]:
    """The symbols that a class which a function gave back stands on in this place: ``Fish`` and ``Animal`` for ``walks(swims(Animal))``."""
    while c is not None and (c := c.above) is not None:
        if c.node_id is not None:
            yield c.node_id


def _holds_no_name(value: Any) -> bool:
    """Whether a class is written where no variable, field or export takes it, so that nobody can name it: ``return class {}``, ``define(class {})``."""
    holder = value.parent
    while holder.type in _UNNAMED:
        holder = holder.parent
    return holder.type not in ("variable_declarator", "public_field_definition", "field_definition", "export_statement", "assignment_expression")


def _position(element: Any, most: int) -> int | None:
    """The place of an element in the list that is written around it, ``[, second]``, if it is one of the first so many. None behind a spread
    one: it stands for any number."""
    place = 0
    for other in element.parent.children:
        if other == element:
            return place
        place += other.type == ","
        if other.type in ("spread_element", "rest_pattern") or place >= most:
            return None
    return None


def _declaration(value: Any) -> Any:
    """The declaration a class or function is given its name by: its own, or its variable's."""
    holder = value.parent
    while holder is not None and holder.type in _UNNAMED:
        holder = holder.parent
    return holder if holder is not None and holder.type == "variable_declarator" else value


def _side_of(this: Any) -> str:
    """What ``this`` and ``super`` are where they stand: the class in a static method, a static field and a ``static {}`` block, else an
    object of it."""
    node = this.parent
    while node is not None and node.type not in ("function_declaration", "function_expression", "generator_function", "program"):
        if node.type in ("class_static_block", "method_definition", "public_field_definition", "field_definition"):
            return "static" if _is_static(node) else "class"
        node = node.parent
    return "class"


def _function_around(node: Any) -> Any:
    """The function a node is written in, or its file."""
    node = node.parent
    while node.parent is not None and node.type not in _FUNCTIONS:
        node = node.parent
    return node


def _numbered(name: str) -> tuple[int, str, str]:
    """The number of a method that shares its name, the name with it and the one without: 2, ``size#2``, ``size``. A private ``#name`` has nothing
    before its mark, and no number."""
    shared, _, number = name.rpartition("#")
    return (int(number), name, shared) if shared and number.isdigit() else (0, name, name)


def _this_parameter(function: Any) -> Any:
    """The type that a function writes for its ``this``."""
    parameters = function.child_by_field_name("parameters")
    first = next((p for p in parameters.named_children if p.type != "comment"), None) if parameters is not None else None
    if first is None or (pattern := first.child_by_field_name("pattern")) is None or pattern.type != "this":
        return None
    return first.child_by_field_name("type")


def _is_static(member: Any) -> bool:
    return member.type == "class_static_block" or any(c.type == "static" for c in member.children)


def _member_name(member: Any) -> str:
    name = member.child_by_field_name("name") or member.child_by_field_name("property")
    return member_key(name) if name is not None else ""


def _value_set(assignment: Any) -> Any:
    """What an assignment puts there in the end: ``made`` of ``this.a = this.b = made``."""
    value = assignment.child_by_field_name("right")
    while value is not None and value.type == "assignment_expression":
        value = value.child_by_field_name("right")
    return value


def _put_on_this(out: dict[str, list[Any]], target: Any, value: Any) -> None:
    target = _unwrap(target)
    taken = _taken(target) if target is not None else None  # also ``this["store"]``
    if taken is not None and _text(_unwrap(taken[0])) == "this":
        out.setdefault(taken[1], []).append(value)
    elif target is not None and target.type.endswith("_pattern"):
        for part in target.named_children:
            _put_on_this(out, part, None)


def _set_on_this(info: ClassInfo) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    # ``this`` of a method and of the arrow functions in it is the object, and of a static one the class; of any other function it is neither
    todo = [m for m in info.body.named_children if _is_static(m) == (info.whose is not None) and _this_parameter(m) is None]
    while todo:
        for c in todo.pop().named_children:
            if c.type in _ASSIGNS:
                _put_on_this(out, c.child_by_field_name("left"), _value_set(c))
            if c.type not in _CLASSES and (c.type not in _FUNCTIONS or c.type == "arrow_function"):
                todo.append(c)
    return out


def _assigned_in(m: Module, scope: Any, name: str) -> bool:
    """Whether code in a part of the file assigns a name."""
    return any(scope.start_byte <= at < scope.end_byte for at in m.assigned.get(name, ()))


def _member_written(left: Any) -> tuple[str, str | None] | None:
    """``("x", "a")`` for ``x.a = 1`` and ``x.a.b = 1``; no member where it may be any: ``x[key] = 1``."""
    target, member = _unwrap(left), None
    if target is None or target.type not in _MEMBERS:
        return None
    while target is not None and target.type in _MEMBERS:
        member = _text(target.child_by_field_name("property")) or None
        target = _unwrap(target.child_by_field_name("object"))
    return (_text(target), member) if target is not None and target.type in ("identifier", "this") else None


def _object_location(ty: Any) -> tuple[str, int | str] | None:
    """The source location of an ordinary object. Framework boxes carry a kind before their location."""
    if ty is not None and ty[0] == "obj" and len(ty[1]) == 2:
        return ty[1]
    return None


def _instance_sites(ty: Any) -> tuple[tuple[str, int] | None, ...]:
    """Construction sites carried beside an ordinary class type, for its instance-local writes."""
    return ty[3] if ty is not None and ty[0] == "class" and len(ty) > 3 else ()


def _agreed(types: list[Any]) -> Any:
    """The type every candidate gives, ``("one of", types)`` when they give different ones or some cannot be read, or
    None when none can. One that is only nothing says nothing."""
    if _NOTHING in types:
        types = [t for t in types if t != _NOTHING]
        if not types:
            return _NOTHING
    if not any(types):
        return None
    if len(types) == 1:
        return types[0]
    options: list[Any] = []
    classes: dict[ClassInfo, int] = {}  # most types are classes, and a union can have hundreds
    for ty in (t or _UNKNOWN for t in types):
        for option in ty[1] if ty[0] == "one of" else [ty]:
            if option[0] != "class":
                options += [option] if option not in options else []
            elif (index := classes.get(option[1])) is None:
                classes[option[1]] = len(options)
                options.append(option)
            elif (prior_sites := _instance_sites(options[index])) or _instance_sites(option):
                sites = tuple(dict.fromkeys((*(prior_sites or (None,)), *(_instance_sites(option) or (None,)))))
                prior = options[index]
                options[index] = (*prior[:2], prior[2] if len(prior) > 2 else None, sites)
    if all(option[0] == "unknown" for option in options):
        return _UNKNOWN
    return options[0] if len(options) == 1 else ("one of", options)


def _awaited(ty: Any) -> list[Any]:
    """What ``Awaited`` makes of a type: also the result of a promise of a promise, and of each member of ``A | B``."""
    if ty and ty[0] == "one of":
        return [result for option in ty[1] for result in _awaited(option)]
    return _awaited(ty[1]) if ty and ty[0] == "promise" else [ty]


def _options(ty: Any) -> list[Any]:
    """Each type that a value of this type can have; one that is not known counts."""
    return ty[1] if ty is not None and ty[0] == "one of" else [ty or _UNKNOWN]


def _preferred_class(ty: Any) -> Any:
    """The declared class preserved among concrete CommonJS alternatives."""
    return ty[3] if ty is not None and ty[0] == "one of" and len(ty) > 3 else None


def _array_item(ty: Any) -> Any:
    """The union of items a positional tuple or an ordinary array can yield."""
    if not ty:
        return None
    return _agreed(list(ty[1])) if ty[0] == "tuple" else ty[1] if ty[0] == "elem" else None


def _run_by_a_call(ty: Any) -> str | None:
    """The function that a call of a value of this type runs: that is all it is, or it stands beside its type."""
    if ty is None or ty[0] not in ("held", "class", "one of"):
        return None
    return ty[1] if ty[0] == "held" else ty[2] if len(ty) > 2 else None


def _like(ty: Any) -> Any:
    """What ``typeof x`` allows, by the type of ``x``: for a function that one, or any other like it."""
    return _agreed([ty, None]) if any(option[0] == "held" for option in _options(ty)) else ty


def _may_be_several(ty: Any) -> bool:
    """Whether the value of a variable says more than the type written on it."""
    return ty is None or ty[0] == "one of"


def _has_object(ty: Any, *also: str) -> bool:
    """Whether a type stands for the very object an expression makes (or for a function a name holds, ``"held"``), not for
    all values of a declared type."""
    return bool(ty) and any(o[0] in ("obj", *also) for o in (ty[1] if ty[0] == "one of" else [ty]))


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


def _with_members(ann: Any) -> list[Any]:
    """The parts of ``A | B | null`` that a value with members can be."""
    return [p for p in _ends_of(ann) if not (p.type in ("literal_type", "predefined_type") and _text(p) in _NO_VALUE)]


def _stands_in(parameter: Any, ann: Any) -> bool:
    """Whether a type names a type parameter: this one, and no other of its name."""
    named = _type_parameters_in(ann).get(_text(parameter.child_by_field_name("name"))) if ann is not None else None
    return named is not None and named[0] == parameter


def _says(parameter: Any, ann: Any) -> bool:
    """Whether the argument for a type says what a type parameter in it is: not for ``keyof T`` and ``NoInfer<T>``."""
    todo = [ann] if ann is not None else []
    while todo:
        node = todo.pop()
        if node.type == "type_identifier" and _type_parameter(node) == parameter:
            return True
        is_silent = node.type == "index_type_query" or (node.type == "generic_type" and _text(node.child_by_field_name("name")) == "NoInfer")
        todo += node.named_children if not is_silent else []
    return False


def _or_its_default(c: ClassInfo, ann: Any) -> Any:
    """The annotation of a member, or the default of the type parameter that it names where nothing else is known of that: ``any`` for ``data: T`` of
    ``interface Read<T = any>``."""
    plain = _plain_type(ann)
    parameter, ty = c.stands.get(_text(plain), (None, None)) if plain is not None and plain.type == "type_identifier" else (None, None)
    default = parameter.child_by_field_name("value") if parameter is not None and ty is None and _stands_in(parameter, plain) else None
    return default.named_children[0] if default is not None else ann


def _depth(ty: Any) -> int:
    """How many object types stand in one another in a type, by what stands for their type parameters."""
    if isinstance(ty, ClassInfo):
        return ty.depth
    return max(map(_depth, ty.values() if isinstance(ty, dict) else ty), default=0) if isinstance(ty, (tuple, list, dict)) else 0


def _as_key(ty: Any) -> Any:
    """A type as a key: two that are equal have the same one."""
    if isinstance(ty, dict):
        return tuple((name, _as_key(held)) for name, held in ty.items())
    return tuple(map(_as_key, ty)) if isinstance(ty, (tuple, list)) else ty


def _is_given_back(ann: Any, name: str) -> bool:
    """Whether a type parameter stands in what a function type gives back: ``() => T``."""
    todo = [ann]
    while todo:
        node = todo.pop()
        returned = node.child_by_field_name("return_type") if node.type == "function_type" else None
        if returned is not None and name in _type_parameters_in(returned):
            return True
        todo += node.named_children
    return False


def _asks_for_no_more(function: Any, asked: Any) -> bool | None:
    """Whether a function that is written out can stand where a function type is asked for: it must not need more than it is given,
    ``(x: number) => {}`` for ``() => void``. None where JavaScript, which has no types, would let it."""
    needed = [p for p in _parameters(function) if _is_required(p) or p.type == "identifier"]
    if _takes_count(asked, len(needed)) or len(needed) <= len(_parameters(asked)):
        return True
    return False if any(p.child_by_field_name("type") is not None for p in needed) else None


def _names_in(ann: Any) -> set[str]:
    """The names of types in a type, those after ``infer`` too."""
    found, todo = set[str](), [ann]
    while todo:
        node = todo.pop()
        if node.type == "type_identifier":
            found.add(_text(node))
        todo += node.named_children
    return found


@lru_cache(maxsize=_MAX_KEPT)
def _type_parameters_in(ann: Any) -> dict[str, tuple[Any, bool]]:
    """The type parameters that a type names, each with whether it stands inside an object or function type there."""
    found: dict[str, tuple[Any, bool]] = {}
    todo = [(ann, False)] if ann is not None else []
    while todo:
        node, inside = todo.pop()
        if node.type == "type_identifier" and (parameter := _type_parameter(node)) is not None:
            found[_text(node)] = parameter, inside or found.get(_text(node), (None, False))[1]
        todo += [(c, inside or node.type in ("object_type", "function_type")) for c in node.named_children]
    return found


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


def _ends_of(ann: Node) -> list[Node]:
    """``A``, ``B`` and ``C`` of ``A | (B | C)``."""
    if ann.type not in ("union_type", "parenthesized_type"):
        return [ann]
    return [part for c in ann.named_children if c.type != "comment" for part in _ends_of(c)]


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


class _LocalScope(dict[str, Any]):
    """Names in the current walk, with the positions of declarations a closure may read later."""

    __slots__ = ("node", "ready_at")

    def __init__(self, node: Node, names: dict[str, Any], ready_at: dict[str, int]) -> None:
        super().__init__(names)
        self.node, self.ready_at = node, ready_at


class _Around:
    """The names that the functions and blocks around a place bind, each found when it is asked for."""

    def __init__(self, walker: _Walker, place: Any) -> None:
        self.walker, self.place = walker, place

    def __contains__(self, name: str) -> bool:
        return self.walker.tr.scope_around(self.walker.m, self.place, name) is not None

    def __getitem__(self, name: str) -> Any:
        walker = self.walker
        scope = walker.tr.scope_around(walker.m, self.place, name)
        return walker.in_scope(scope, name)


class _Walker:
    """One file: walks every statement, keeps scopes and the class stack, and emits edges."""

    def __init__(self, tracer: TsCallTracer, m: Module, cls: ClassInfo | None = None, called_on: _On | None = None) -> None:
        self.tr = tracer
        self.m = m
        self.scopes: list[dict[str, Any] | _Around] = []  # innermost last: one per function and per block
        self.functions = 0  # how many functions the walk is inside
        self.classes: list[ClassInfo | None] = [cls] if cls is not None else []
        self.pending: dict[tuple[int, int], list[Any]] = {}
        self.apart: dict[int, Any] = {}  # node of the pattern of a parameter -> the type of what it takes apart
        self.edges: list[Edge] = []
        self.names: list[str | None] = []  # constants whose name the current call uses for the function they hold
        self.typed_names: list[str | None] = []  # those of them that have a type of their own: called as well as what they hold
        self.possible: list[tuple[_Place, str, str]] = []  # (where, caller, target) where only the compiler can choose
        symbols = tracer.symbols_of(m)
        self.lines, self.kinds, self.functions_at = symbols.lines, symbols.kinds, symbols.functions_at
        self.outside = m.component or f"{m.path}:{Path(m.path).name}:File"  # whose code that is which stands in no other symbol
        self.receiver: tuple[Extent, Any] | None = None  # see `type_of_receiver`
        self.steps: dict[int, Any] = {}  # node of a step of ``a.b().c()`` -> its type, with the names that the scopes have now; see `forget`
        self.fields = FieldUses(self)
        self.places: dict[int, dict[int, int]] = {}  # the arguments of a call -> each of them, by its place, up to the first spread one
        self.accepted: dict[tuple[int, str, int], bool] = {}  # (the arguments of a call, a function) -> whether it can take them
        self.holders: list[str] = []  # the symbols of the functions the walk is inside, innermost last
        self.building: set[str] = set()  # the module-level names whose value the walk is in
        self._bound: dict[tuple[str, str], tuple | None] = {}  # (name, member of a namespace or "") -> its binding
        self.entered_scopes: dict[int, dict[str, Any]] = {}  # those that a value around which the walk is not stands in
        self.classes_at: dict[int, ClassInfo | None] = {}
        self.called_on = called_on  # a method of the first class runs on the second one, so ``this`` is that
        if called_on is not None and called_on[0].body is not None:
            self.classes_at[called_on[0].body.parent.id] = called_on[0]
        self.given: dict[int, Any] = {}  # node of a value or declaration -> the type it gives a variable
        self.this_round: dict[int, Any] = {}  # the same, while one of them needs itself
        self.last_round: dict[int, Any] = {}
        self.open: dict[int, int] = {}  # what is being found, with its place in the row
        self.needs: dict[int, int] = {}  # one that is found in this round -> the first of those still open that it needs
        self.lowest = 0  # the place of the first one that what is being found just now has needed
        self.is_circle = False
        self.come_around = _EachWay(lambda value: value if len(value) > 3 else (*value, "around"))
        self.at_rest = _EachWay(lambda value: value if len(value) == 3 else value[:3])

    # -- owners and edges ------------------------------------------------------------------------------------------

    def owner(self, line: int, *, walking: bool = True) -> str:
        """Innermost symbol around ``line``. A top-level initializer belongs to the module unless it defines a wrapped function."""
        if self.holders:
            return self.holders[-1]
        if walking and not self.functions:
            cls = self.cls()
            if cls is not None and cls.node_id is not None:
                return cls.node_id
            for name in self.building:
                if (symbol := self.m.decls.get(name)) is not None:
                    node = self.tr.graph.get_node(symbol)
                    if node is not None and "wrapper" in (node.metadata or {}):
                        return symbol
            return self.outside
        symbol = self.tr.symbol_at(self.m, line)
        return self.outside if symbol is None or (not walking and self.kinds.get(symbol) == NodeKind.CONSTANT) else symbol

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

    def shadows_self_call(self, named: Any, target: str) -> bool:
        """A local binding or a write to the module binding can change the target of a bare self call."""
        name = _unwrap(named)
        if name is None or name.type != "identifier":
            return False
        text = _text(name)
        scope = self.tr.scope_of(self.m, name)
        if scope is None:
            flow = self.tr.flow(self.m, text, self.m.tree.root_node)
            if flow is None:
                return False
            values = flow.at(name)
            if not values:
                return True
            pending, seen, proved = list(values), set(), False
            while pending:
                held = pending.pop()
                if held in seen:
                    continue
                seen.add(held)
                value = held.node
                if held.how == "declared" and value is not None:
                    value = value.child_by_field_name("value")
                if held.how != "own" and (value := _unwrap(value)) is not None and value.type == "identifier":
                    if held.how == "set" and _text(value) == text and (before := flow.at(value)):
                        pending.extend(before)
                        continue
                    return True  # a declaration alone does not prove the value read by another assignment
                functions = self.tr.set_to(self.m, text, held)
                if not functions or any(
                    module is not self.m or function is None or self.symbol_of(function) != target for module, function in functions
                ):
                    return True
                proved = True
            return not proved
        symbol = self.tr.graph.get_node(target)
        if symbol is None:
            return False
        owner = scope
        while owner.parent is not None:
            if owner.type in _FUNCTIONS and self.symbol_of(owner) == target:
                own_name = _text(owner.child_by_field_name("name"))
                if text in (symbol.name, own_name):
                    local = self.lookup(text, name)
                    # A named function expression declares its own name, unless a parameter or local shadows it.
                    return not (
                        scope == owner
                        and owner.type == "function_expression"
                        and local is not None
                        and local[0] == "function"
                        and local[2] == (self.m.path, extent(owner))
                    )
            owner = owner.parent
        return False

    def edge(self, site: Any, named: Any, target: str | None, tier: str, kind: str, etype: EdgeType = EdgeType.CALLS) -> None:
        """One link for one call; *named*: what is called, as it is written."""
        if target is None:
            return
        place = self.place(site, named)
        caller = self.owner(place["call_line"])
        if caller == target and kind == "call" and self.shadows_self_call(named, target):
            return
        for built in self.building:
            self.tr.built[self.m.path, built].append((target, 0.8 if tier == "receiver_method" else 1.0, place))
        if self.names:
            self.tr.used += [(place, caller, name, 1.0) for name in self.names if name is not None]
        for name in self.typed_names:
            if name is not None and name != caller:
                self.tr.called[caller, name] += places_of(place)
                metadata = {"resolution_tier": tier, **place, "call_kind": kind, "language": "typescript"}
                self.edges.append(Edge(source_id=caller, target_id=name, type=etype, metadata=metadata))
        if caller == target:
            if kind == "new":  # ``static readonly ZERO = new Vec(0)``
                self.tr.own_built.setdefault(target, set()).add((site.start_point[0] + 1, site.start_point[1]))
            if kind != "call":
                return
            etype = EdgeType.CALLS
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
        if caller in self.m.installations and (installed := self.tr.graph.get_node(caller)) is not None:
            enclosing = (installed.metadata or {}).get("nested_in")
            if enclosing and enclosing != target:
                self.edges.append(
                    Edge(
                        source_id=enclosing,
                        target_id=target,
                        type=EdgeType.REFERENCES,
                        confidence=conf,
                        metadata={**place, MEMBER_DEPENDENCY: True, "language": "typescript"},
                    )
                )

    def _tier(self, mod: Module) -> str:
        return "same_file" if mod is self.m else "import_resolved"

    def node_of(self, b: tuple | None) -> tuple[str | None, str]:
        """(graph node id, tier) of a module-level binding."""
        if b is not None and b[0] == "cjs":
            value = self.tr.value_ty(b)
            ty = _preferred_class(value) or value
            node = ty[1].node_id if ty is not None and ty[0] == "static" else _run_by_a_call(ty)
            return node, self._tier(b[1]) if node is not None else ""
        if b is None or b[0] != "local":
            return None, ""
        _, module, name = b
        if name in module.mutable_functions and (binding := module.decls.get(name)) is not None:
            return binding, self._tier(module)
        held = self.tr.held_by(b)
        if held is not b:
            (self.typed_names if self.tr.has_own_type(b) else self.names).append(b[1].decls.get(b[2]))
        _, mod, name = held
        nid = mod.decls.get(name)
        return nid, self._tier(mod)

    # -- traversal -------------------------------------------------------------------------------------------------

    def run(self) -> None:
        for name, body in self.m.types.items():
            if body is not None and body.parent.type == "interface_declaration":
                self.link_bases(body.parent, None, self.m.decls.get(name))
        for child in self.m.tree.root_node.children:
            if child.type not in ("ERROR", "import_statement"):
                self.walk(child)
        self.steps = {}  # some stay for what the file gives to functions, see `ts_given`

    def rest(self) -> None:
        """The walk is over. The walker stays for the calls that it has noted, see `Given` and `Sends`: what it is asked about them it finds out again,
        by the types that the walk has told each function (``pending``) and has found for the last call (``receiver``)."""
        self.edges, self.possible, self.steps, self.apart, self.places, self.accepted, self._bound = [], [], {}, {}, {}, {}, {}
        self.given, self.this_round, self.last_round, self.entered_scopes, self.classes_at = {}, {}, {}, {}, {}
        self.fields.found = {}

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
        return _agreed([self.infer_there(value) for value in map(_unwrap, returned_by(function)) if value is not None])

    def in_markup(self, node: Any) -> bool:
        return self.m.code is not None and self.m.code.markup[0] <= node.start_byte < self.m.code.markup[1]


    def link_bases(self, declaration: Any, info: ClassInfo | None, node_id: str | None = None) -> None:
        """EXTENDS and IMPLEMENTS from a class or interface to each one of the project that its head names, and IMPLEMENTS from each
        method of the class to the one of theirs that it takes the place of. A base that is none of the project's is noted on
        the class: its code may call these methods, and no line of the project shows it."""
        node_id = info.node_id if info is not None else node_id
        sides = [("class", info), ("static", info.itself)] if info is not None else []
        outside: list[dict[str, str]] = []
        for clause in (c for h in declaration.named_children for c in (h.named_children if h.type == "class_heritage" else [h])):
            kind = _BASES.get(clause.type)
            if kind is None or node_id is None:
                continue
            for nth, base in enumerate(clause.named_children):
                if base.type in ("type_arguments", "comment"):
                    continue
                name = base.child_by_field_name("name") if base.type == "generic_type" else base
                if (local := self.lookup(_text(name))) is not None:
                    c = local[1] if local[0] == "static" else None
                    target = c.node_id if c is not None else None
                elif kind == EdgeType.IMPLEMENTS and self.tr.is_shadowed(name):
                    c, target, local = None, None, _UNKNOWN
                else:
                    b = self.tr.bind_reference(self.m, name)
                    held = self.tr.held_by(b) if b is not None else None
                    c = held[1].classes.get(held[2]) if held is not None else None
                    target = held[1].decls.get(held[2]) if held is not None else None
                    if c is None and target is None and kind == EdgeType.EXTENDS and (c := self.class_value(name)) is not None:
                        target = c.node_id  # ``extends walks(Animal)``
                used = self.tr.graph.get_node(target) if target not in (None, node_id) else None
                if used is None or used.kind not in _CAN_BE_BASE:
                    if c is None and target != node_id:
                        outside.append(self.tr.outside_name(self.m, name, is_local=local is not None))
                    continue
                metadata = {"is_direct": True, "language": "typescript"}
                on = [self.tr.note_prefix + base for base in _stands_on(c)]
                said = metadata | nth_base(nth) | ({"on": on} if on else {})
                self.edges.append(Edge(source_id=node_id, target_id=used.id, type=kind, metadata=said))
                for how, mine in sides:
                    theirs = c if how == "class" or c is None else c.itself
                    if mine is None or theirs is None:  # an interface asks nothing of the class itself
                        continue
                    for method, own in mine.methods.items():
                        replaced = self.tr.method_of(theirs, method) if method != "constructor" else None
                        if replaced is not None and self.tr.kind_of(own) == self.tr.kind_of(replaced[1]):
                            has_code = any(f.child_by_field_name("body") is not None for f in replaced[0].functions.get(method, ()))
                            more = {**metadata, **({"replaces_code": True} if has_code else {})}
                            self.edges.append(Edge(own, replaced[1], EdgeType.IMPLEMENTS, confidence=TAKES_PLACE, metadata=more))
                        elif self.is_asked_for(theirs, own):
                            found = {**self.place(name, name), "language": "typescript", "asked_for": self.tr.note_prefix + used.id}
                            self.edges.append(Edge(source_id=node_id, target_id=own, type=EdgeType.REFERENCES, metadata=found))
        if node_id is not None and (node := self.tr.graph.get_node(node_id)) is not None:
            kept = {key: held for key, held in (node.metadata or {}).items() if key not in (OUTSIDE_BASES, BASE_ASKED)}
            index = self.tr.base_parameter(info) if info is not None else None
            if index is not None and (function := self.symbol_of(_function_around(declaration))) is not None:
                kept[BASE_ASKED] = [self.tr.note_prefix + function, index]
            node.metadata = {**kept, OUTSIDE_BASES: outside} if outside else kept

    def is_asked_for(self, base: ClassInfo, method: str) -> bool:
        """Whether a getter or setter stands for a field that a base declares, ``interface HasSize { size: number }``: whoever has the
        base reads the field, and runs it. The class that says so has to have it."""
        node = self.tr.graph.get_node(method)
        if node is None or "accessor" not in (node.metadata or {}):
            return False
        return any(node.name in k.fields or node.name in k.typed for k in self.tr._chain(base, node.name))

    def lookup(self, name: str, read: Node | None = None) -> Any:
        for scope in reversed(self.scopes):
            if name in scope:
                found = scope[name]
                if found is _UNKNOWN and read is not None and isinstance(scope, _LocalScope):
                    # A closure can run once an outer declaration has finished, including one whose initializer holds the closure.
                    if scope.ready_at.get(name, -1) > read.start_byte and scope.node.start_byte < _function_around(read).start_byte:
                        return self.in_scope(scope.node, name)
                return found
        return None

    def in_scope(self, scope: Any, name: str) -> Any:
        """The type a scope gives a name, even before the walk reaches its declaration."""
        found = self.enter(scope).get(name, _UNKNOWN)
        if found is not _UNKNOWN or self.tr.flow(self.m, name, scope) is not None:
            return found
        declarations = self.tr.variable(self.m, name, scope).declarations
        declarator = next((d for d in declarations if d.type == "variable_declarator"), None)
        return (self.of_declarator(declarator, name) if declarator is not None else None) or _UNKNOWN

    def block_scope(self, block: Any) -> dict[str, Any]:
        """The names a block binds for itself; its functions and classes are known in all of it (hoisting)."""
        found = self.tr._blocks[self.m.path]
        if block.id not in found:  # each function inside the block asks again, with a walker of its own
            found[block.id] = self._names_of_block(block)
        names, ready_at = found[block.id]
        return _LocalScope(block, names, ready_at) if ready_at else dict(names)

    def _names_of_block(self, block: Any) -> tuple[dict[str, Any], dict[str, int]]:
        """What `block_scope` starts from, and the ends of the declarations that a closure may read later."""
        ready_at: dict[str, int] = {}
        scope: dict[str, Any] = dict.fromkeys(_block_names(block, ready_at), _UNKNOWN)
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
                if value.type in _CLASSES and (info := self.tr.class_info(self.m, value)) is not None:
                    scope[name] = ("static", info)
                elif value.type in _FUNCTIONS:
                    scope[name] = self.type_of_function(nid, value)
        return scope, ready_at

    def type_of_function(self, symbol: str, function: Any) -> tuple[str, str, tuple[str, Extent]]:
        """The type of a name for a function inside another one: with where it stands, and not with its node, for a type outlives the tree."""
        return "function", symbol, (self.m.path, extent(function))

    def function_of(self, ty: Any) -> tuple[Module, Node]:
        """The function of such a type and its file, for an object or a list can bring it from another one."""
        return self.tr.function_at(ty[2])

    def bind(self, name: str, ty: Any) -> None:
        """Give a declared name its type, in the scope that declares it."""
        scope = next((s for s in reversed(self.scopes) if name in s), self.scopes[-1])
        if isinstance(scope, dict):  # not `_Around`, which finds the names of a place by itself
            scope[name] = ty

    def declared(self, declarator: Any) -> dict[str, Any]:
        """The type that a declaration inside a function or file gives each of its names."""
        name, value, ann = (declarator.child_by_field_name(part) for part in ("name", "value", "type"))
        if name is None or name.type not in ("identifier", "object_pattern", "array_pattern"):
            return {}
        function = _unwrap(value)
        if name.type == "identifier" and function is not None and function.type in _FUNCTIONS:
            if (held := self.symbol_of(function)) is not None:
                return {_text(name): self.type_of_function(held, function)}
        ty = self.tr.ty_from_annotation(self.m, ann) if ann is not None else None
        declared = ty  # of ``A | B``, the value says which one it is
        if _may_be_several(ty) and value is not None:
            ty = self.infer(value)
            if _has_object(ty) and ann is not None:
                ty = None
            home = self.tr.scope_of(self.m, name)
            ty = self.tr.as_written(self.tr.after_writes(self.m, _function_around(declarator), _text(name), ty, home), declared)
        return {_text(name): ty} if name.type == "identifier" else self.destructured(name, ty, value) if ty else {}

    # -- variables that change -------------------------------------------------------------------------------------

    def here(self, name: Any) -> Any:
        """What a name that a function or a block binds stands for at the place that reads it; None for one of the file."""
        text = _text(name)
        local = self.lookup(text, name)
        if local is None or (text not in self.m.assigned and text not in self.m.mutable_functions):
            return local  # it keeps what its declaration gives it
        scope = self.tr.scope_of(self.m, name)
        flow = self.tr.flow(self.m, text, scope) if scope is not None else None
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
        if not _may_be_several(declared):
            return declared
        types = []
        for value in sorted(values, key=lambda v: (v.node.start_byte if v.node is not None else -1, v.how)):
            ty = self.gives(flow, value)
            if ty is None and written is None:
                ty = self.first_type(flow)
                if value.how != "set" or self.is_untyped(value.node):
                    types.append(None)  # that one, or anything
            if ty is not None and ty[0] == "obj" and written is None and (first := self.first_type(flow)) is not None:
                ty = (*ty[:3], first)  # ``form = { ...methods }``: what it does not show is as in the type that it has to fit
            types.append(("held", ty[1]) if ty is not None and ty[0] == "function" else self.tr.as_written(ty, declared))
        around = flow.scope if flow.scope.type in _FUNCTIONS or flow.scope.parent is None else _function_around(flow.scope)
        home = flow.scope if flow.scope.parent is not None else None
        return self.tr.after_writes(self.m, around, flow.name, _agreed(types), home)

    def first_type(self, flow: Flow) -> Any:
        """The type that TypeScript gives a variable for its first value."""
        first = next((d for d in flow.declarations if d.type == "variable_declarator"), None)
        if first is None or first.child_by_field_name("value") is None or not self.m.typed:
            return None
        ty = self.gives(flow, Held("declared", first))
        return ty if ty is not None and all(option[0] in _OF_A_TYPE for option in _options(ty)) else None

    def is_untyped(self, value: Any) -> bool:
        """Whether a value is one that TypeScript checks nothing of: ``x as any``, or a parameter without a type."""
        cast, value = _cast_type(value), _unwrap(value)
        scope = self.tr.scope_of(self.m, value) if cast is None and value.type == "identifier" else None
        for p in _parameters(scope) if scope is not None and scope.type in _FUNCTIONS else ():
            if _text(p.child_by_field_name("pattern") or p) == _text(value):
                cast = p.child_by_field_name("type")
                return cast is None or _text(_plain_type(cast)) == "any"
        return cast is not None and _text(_plain_type(cast)) == "any"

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
        if value.how == "iterated" and given is not None:
            ty = self.settled(node.id, lambda: self.standing_at(given, lambda: self.loop_item(node, given)))
            return self.item_bindings(_unwrap(node.child_by_field_name("left")), ty).get(flow.name)
        pattern = _unwrap(node.child_by_field_name("left")) if value.how == "taken" else None
        if pattern is not None and pattern.type == "array_pattern" and _unwrap(given).type == "array":  # ``[x, y] = [y, x]``
            given, pattern = array_binding_value(pattern, flow.name, _unwrap(given)), None
        if given is None:
            return None
        ty = self.settled(given.id, lambda: self.standing_at(given, lambda: self.infer(given)))
        if pattern is not None and ty is not None and ty != _NOTHING:
            return ty[1] if pattern.type == "array_pattern" and ty[0] == "elem" else self.destructured(pattern, ty, given).get(flow.name)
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
        round before, until none changes.

        What one of them gets from the circle comes around. The way of a value of a package is marked there: it is still that one where it
        is handed on, ``client = client || create()``, and somewhere further on after another step, ``wait = wait.info()``. Else each round
        would find longer ways than the one before."""
        if key in self.given:
            return self.given[key]
        if key in self.this_round:
            on = self.open.get(self.needs.get(key, -1))
            self.lowest = min(self.lowest, on if on is not None else self.lowest)
            return self.this_round[key] if on is None else self.come_around(self.this_round[key])
        if key in self.open:
            self.is_circle = True
            self.lowest = min(self.lowest, self.open[key])
            return self.come_around(self.last_round.get(key, _NOTHING))
        if len(self.open) >= _MAX_OPEN:
            return None
        is_first, at, before = not self.open, len(self.open), self.lowest
        self.open[key] = at
        for _ in range(_MAX_ROUNDS if is_first else 1):
            if is_first:
                self.this_round, self.is_circle, self.needs = {}, False, {}
            self.lowest = at
            ty = self.this_round[key] = self.at_rest(compute())
            if not is_first or not self.is_circle or self.this_round == self.last_round:
                break
            self.last_round = self.this_round
        else:
            self.this_round = dict.fromkeys(self.this_round)
        del self.open[key]
        is_around = self.lowest < at  # one that is still open needs this one, and this one needs it
        if is_around:
            self.needs[key] = list(self.open)[self.lowest]
        self.lowest = min(before, self.lowest)
        if is_first:
            self.given.update({k: None if v == _NOTHING else v for k, v in self.this_round.items()})
            self.this_round, self.last_round = {}, {}
            self.come_around.done, self.at_rest.done = {}, {}
            return self.given[key]
        return self.come_around(ty) if is_around else ty

    def standing_at(self, node: Any, compute: Callable[[], Any]) -> Any:
        """What *compute* finds with the names that are known where a node is written."""
        before = self.scopes, self.classes, self.steps
        self.scopes, self.classes, self.steps = [_Around(self, node)], [self.class_at(node)], {}
        try:
            return compute()
        finally:
            self.scopes, self.classes, self.steps = before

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
        if scope.type == "for_in_statement":
            names.update(self.loop_bindings(scope))
        return names

    def loop_bindings(self, loop: Any) -> dict[str, Any]:
        """The declared names of a loop and the parts of its item that they receive."""
        if loop.child_by_field_name("kind") is None:
            return {}
        bindings = self.item_bindings(loop.child_by_field_name("left"), self.loop_item(loop, loop.child_by_field_name("right")))
        return {name: self.received(loop, name, ty) for name, ty in bindings.items()}

    def loop_item(self, loop: Any, right: Any) -> Any:
        """The item of a for-of loop, before any pattern takes it apart."""
        if right is None or not any(child.type == "of" for child in loop.children):
            return None
        written = _unwrap(right)
        plain_list = written.type == "array" and (written == right or _cast_type(right) is None)
        iterable = self.items(written, 0, at_once=True) if plain_list else self.infer(right)
        items = []
        for option in _options(iterable):
            if option[0] == "map" and len(option) == 3:
                items.append(("tuple", (option[2], option[1])))
            elif option[0] == "map" and self.m.path.endswith(".vue") and self.in_markup(loop):
                # A Vue v-for over an object yields its values, including when the template names a key or index.
                items.append(option[1])
            else:
                items.append(_array_item(option))
        return _agreed(items)

    def item_bindings(self, pattern: Any, ty: Any) -> dict[str, Any]:
        if pattern is None or ty is None:
            return {}
        if pattern.type == "identifier":
            return {_text(pattern): ty}
        if pattern.type == "object_pattern":
            return self.destructured(pattern, ty)
        if pattern.type != "array_pattern":
            return {}
        out = {}
        for part in pattern.named_children:
            if part.type == "rest_pattern":
                break
            if part.type in ("identifier", "array_pattern", "object_pattern"):
                out.update(self.item_bindings(part, self.pattern_item(ty, part)))
        return out

    @staticmethod
    def pattern_item(ty: Any, part: Any) -> Any:
        items = []
        for option in _options(ty):
            if option[0] == "tuple" and (index := _position(part, len(option[1]))) is not None:
                items.append(option[1][index])
            else:
                items.append(option[1] if option[0] == "elem" else None)
        return _agreed(items)

    def received(self, home: Any, name: str, ty: Any) -> Any:
        """The type of a parameter or of a loop's variable, with what the code there puts into it if it is a list of JavaScript."""
        return self.tr.with_added(self.m, home, name, ty) if _is_plain(self.m) else ty

    def infer_there(self, value: Any) -> Any:
        """The type of a value, with the names that are known where it is written."""
        ty = self.standing_at(value, lambda: self.infer(value))
        return ("held", ty[1]) if ty is not None and ty[0] == "function" else ty

    def entered(self, block: Any) -> dict[str, Any]:
        """The scope of a block, a loop or a ``catch``."""
        scope = self.block_scope(block)
        if block.type == "catch_clause" or (block.type == "for_in_statement" and block.child_by_field_name("kind") is not None):
            names: set[str] = set()
            _pattern_names(block.child_by_field_name("left" if block.type == "for_in_statement" else "parameter"), names)
            scope.update(dict.fromkeys(names, _UNKNOWN))
        return scope

    def walk(self, node: Node) -> None:
        """Resume each parent after its child, so bindings and their cleanup stay in source order."""
        pending = [self.visit_scoped(node)]
        while pending:
            child = next(pending[-1], None)
            if child is None:
                pending.pop()
            else:
                pending.append(self.visit_scoped(child))

    def visit_scoped(self, node: Node) -> Iterator[Node]:
        if node.type == "ERROR":
            return
        if node.type in _BLOCKS:
            known = len(self.steps)
            self.scopes.append(self.entered(node))
            try:
                yield from self.visit(node)
            finally:
                self.scopes.pop()
                self.forget(known)
            return
        member = None
        if node.type in _MEMBERS_WITHOUT_FUNCTION_SCOPE and (cls := self.cls()) is not None:
            name = node.child_by_field_name("name") or node.child_by_field_name("property")
            side = cls.side("static" if _is_static(node) else "class")
            member = side.methods.get(member_key(name))
        if member is None:
            yield from self.visit(node)
            return
        self.holders.append(member)
        try:
            yield from self.visit(node)
        finally:
            self.holders.pop()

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
            uses = _uses(node)
            if target is not None:
                if taken[1] in self.tr.prototype_names:
                    receiver = self.type_of_receiver(taken[0])
                    if (replacement := self.prototype_member(receiver, taken[1], node)) and target == self.declared_method(receiver, taken[1])[0]:
                        target, tier = replacement, "receiver_method"
                self.used_without_a_call(node, target, tier, uses)
                if self.tr.kind_of(target)[1] is not None:
                    return
            else:
                self.may_be_read(node, self.infer(taken[0]), taken[1], uses)
        if taken[1] in self.tr.fields:
            self.fields.member(node, *taken)

    def taken_apart(self, pattern: Any) -> None:
        """``const { size } = box`` and ``({ size }: Box) => size`` read ``box.size``."""
        keys = [part.child_by_field_name("key") or part.child_by_field_name("left") or part for part in pattern.named_children]
        named = {name: key for key in keys if (name := _pattern_key(key)) is not None}
        names = {name: key for name, key in named.items() if name in self.tr.used_uncalled or name in self.tr.fields}
        ty = self.of_pattern(pattern) if names else None
        holder = pattern.parent
        opaque = all(option[0] in ("unknown", "package") for option in _options(ty))
        value = holder.child_by_field_name("value") if opaque and holder.type == "variable_declarator" else None
        for name, key in names.items() if ty is not None or value is not None else ():
            target, tier = self.member(ty, name)
            if target is not None:
                self.used_without_a_call(key, target, tier, (False,))
            else:
                self.may_be_read(key, ty, name, (False,))
                self.fields.taken(key, ty, name, value)

    def of_pattern(self, pattern: Any) -> Any:
        """The type of what a pattern takes apart, also of one inside another: ``{ first: { size } }``, ``[{ size }]``."""
        around = pattern.parent
        if around.type == "assignment_pattern" and around.parent.type != "formal_parameters":  # ``{ first: { size } = none }``
            pattern, around = around, around.parent
        if around.type == "pair_pattern":
            prop = _pattern_key(around.child_by_field_name("key"))
            return self.member_ty(self.of_pattern(around.parent), prop) if prop is not None else None
        if around.type == "array_pattern":
            return self.pattern_item(self.of_pattern(around), pattern)
        written, value = around.child_by_field_name("type"), around.child_by_field_name("right") or around.child_by_field_name("value")
        ty = self.apart.get(pattern.id) or (self.tr.ty_from_annotation(self.m, written) if written is not None else None)
        if ty is None and value is not None and around.type in _HANDS_OVER:
            ty = self.loop_item(around, value) if around.type == "for_in_statement" else self.infer(value)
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

    def may_be_read(self, node: Any, ty: Any, name: str, uses: tuple[bool, ...]) -> None:
        """A getter or setter of one of the types that a value can have may run: ``x.size`` of an ``x: Box | { size: number }``."""
        found: list[str | None] = []
        for option in self.with_member(ty, name) if ty is not None and ty[0] == "one of" else ():
            member = self.member(option, name)[0]
            if member is not None and self.tr.kind_of(member)[1] is not None:
                found += [self.tr.of_that_name(member, static=option[0] == "static", written=written) for written in uses]
        self.may_run(node, node, found)

    def hand_on(self, named: Any, function: str, *, installed: bool = False, sure: float = 1.0) -> None:
        """Code names a function without calling it: a constant whose value it stands in depends on it, or else who names it does."""
        place = self.place(named, named)
        if installed:
            place[INSTALLED_FUNCTION_BODY] = True
        for built in self.building:
            self.tr.built[self.m.path, built].append((function, sure, place))
        if self.functions or not any(self.tr.constant((self.m.path, built)) for built in self.building):
            self.tr.used.append((place, self.owner(place["call_line"]), function, sure))

    def read(self, node: Any) -> None:
        """A module-level name that code uses, its own module's or an imported one."""
        name, parent = _text(node), node.parent
        if parent.type in _BINDS and parent.child_by_field_name(_BINDS[parent.type]) != node:
            return
        if (name in self.m.mutable_functions or self.m.decls.get(name) in self.m.function_bindings) and _uses(node) == (True,):
            return  # assigning a new function does not read the value it replaces
        if (local := self.lookup(name)) is not None:
            mutable = self.mutable_local(node, name)
            symbol = mutable or (local[1] if local[0] == "function" else local[1].node_id if local[0] == "static" else None)
            if symbol is not None and self.is_named(node, node, symbol):  # of an inner one only the code around it knows
                self.tr.used.append((self.place(node, node), self.owner(self.written_at(node)[0] + 1), symbol, 1.0))
                if mutable is not None:
                    self.use_mutable_values(node, node, mutable)
            return
        if (name, "") not in self._bound:
            self._bound[name, ""] = self.tr.bind_module_name(self.m, name) or self.store_of(node)
        b, whole = self._bound[name, ""], node
        if b is not None and b[0] == "ns" and parent.type == "member_expression":
            node, whole = parent.child_by_field_name("property"), parent
            member = _text(node)
            if (name, member) not in self._bound:
                self._bound[name, member] = self.tr.namespace_member(self.m, b, member)
            b = self._bound[name, member]
        elif b is not None and b[0] == "ns" and name in self.m.required and name not in self.m.assigned:
            target = b[1]
            if self.tr.commonjs_exports(target).values:
                b = self.tr.resolve_export(target, "default")
        if b is not None and b[0] == "cjs":
            value = self.tr.value_ty(b)
            symbol = value[1].node_id if value is not None and value[0] == "static" else _run_by_a_call(value)
            if symbol is not None and self.is_named(node, whole, symbol):
                self.hand_on(node, symbol)
            return
        if b is None or b[0] != "local":
            return
        used = (b[1].path, b[2])
        symbol = b[1].decls.get(b[2])
        by_name = symbol is not None and (
            b[2] in b[1].functions or symbol in b[1].function_bindings or symbol == b[1].component or symbol.endswith(_NAMED_KINDS)
        )
        if symbol is not None and by_name and self.is_named(node, whole, symbol):
            self.hand_on(node, symbol)  # ``fetchChunks(all, assertCoversKeys)``, ``createApp(App)``
            if b[2] in b[1].mutable_functions:
                self.use_mutable_values(node, whole, symbol)
        if name in self.m.required and b[1] is not self.m and self.read_imported_member(whole):
            if (constant := self.tr.constant(used)) is not None:
                self.hand_on(node, constant)
            return
        for built in self.building:
            if (self.m.path, built) != used:
                self.tr.built[self.m.path, built].append((used, 1.0, self.place(node, node)))
        if self.functions or not any(self.tr.constant((self.m.path, built)) for built in self.building):
            at = self.written_at(node)
            self.tr.reads[self.owner(at[0] + 1), used].append((self.lines, at))

    def read_imported_member(self, root: Node) -> bool:
        """Track the selected value of an imported object in place of all its dependencies."""
        selected = root
        while (around := selected.parent) is not None and (taken := _taken(around)) is not None and taken[0] == selected:
            selected = around
        if selected == root or (uses := _uses(selected)) == (True,):
            return False
        value = self.infer(selected)
        if value is None:
            return False
        symbol = value[1].node_id if value[0] == "static" else _run_by_a_call(value)
        if symbol is None:
            return False
        if not _is_called(selected):
            if value[0] == "static":
                self.hand_on(selected, symbol)
            else:
                self.used_without_a_call(selected, symbol, "receiver_method", uses)
        return True

    def mutable_local(self, node: Any, name: str) -> str | None:
        """The symbol of a reassigned lexical binding, by its declaration."""
        if (places := self.m.mutable_functions.get(name)) and (scope := self.tr.scope_of(self.m, node)) is not None:
            for declared in self.tr.variable(self.m, name, scope).declarations:
                if (binding := places.get((declared.start_point.row + 1, declared.start_point.column))) is not None:
                    return binding
        return None

    def mutable_values(self, whole: Any, binding: str) -> tuple[list[str], bool]:
        """Which functions this use can see in a mutable binding, and whether only one value can reach it."""
        options = {
            value[1] if value[0] in ("function", "held") and value[1] != binding else None
            for value in _options(self.infer(whole))
        }
        functions = sorted(value for value in options if value is not None)
        return functions, len(options) == 1 and bool(functions)

    def use_mutable_values(self, named: Any, whole: Any, binding: str) -> None:
        functions, exact = self.mutable_values(whole, binding)
        for function in functions:
            self.hand_on(named, function, sure=1.0 if exact else MAY_RUN)

    def is_named(self, name: Any, whole: Any, symbol: str) -> bool:
        """Whether code names a function, a class or an enum itself, as in ``show(Shop)``, ``[Shop]`` and ``x instanceof Shop``. A call, a base
        of a class and a member read that resolves, ``Shop.make()``, have a link of their own. A member write still uses its receiver.
        *whole*: ``shop.Kind`` for the name ``Kind``."""
        named, around = self.tr.graph.get_node(symbol), whole.parent
        if named is None or _is_called(whole) or around.type in ("extends_clause", "class_heritage"):
            return False
        if named.kind not in (NodeKind.CLASS, NodeKind.ENUM):
            return True
        return (taken := _taken(around)) is None or taken[0] != whole or _uses(around) == (True,) or self._resolved(around)[0] is None

    def visit(self, node: Node) -> Iterator[Node]:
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
            if t == "class" or (node.start_point.row + 1, node.start_point.column) in self.m.class_values:
                info = self.tr.class_info(self.m, node)
            elif not self.scopes:
                info = self.m.classes.get(_text(node.child_by_field_name("name")))
            elif local is not None and local[0] == "static":
                info = local[1]
            if info is None:
                info = self.tr.class_info(self.m, node)
            if t == "class" and info is not None and info.node_id is not None and _holds_no_name(node):
                self.hand_on(node, info.node_id)
            if info is not None:
                self.link_bases(node, info)
            known = len(self.steps)
            self.classes.append(info)
            if own := self.own_name(node, info):
                self.scopes.append(own)
            for c in node.named_children:
                if (c.named_child_count or c.type in _READS) and c.type not in _NO_CALLS:
                    yield c
            if own:
                self.scopes.pop()
            self.classes.pop()
            self.forget(known)
            return
        if t in _FUNCTIONS:
            yield from self.function(node)
            return
        if t == "variable_declarator":
            value = node.child_by_field_name("value")
            name = node.child_by_field_name("name")
            if value is not None:
                if not self.scopes and not self.classes and _unwrap(value).type not in _FUNCTIONS:
                    _pattern_names(name, self.building)
                yield value
                if not self.scopes:
                    self.building = set()
            if name is not None and name.type.endswith("_pattern"):
                yield name  # its default values may call
            local = self.lookup(_text(name)) if name is not None else None
            if local is not None and local[0] == "function":
                return
            for declared, ty in self.declared(node).items() if self.scopes else ():
                self.bind(declared, ty or _UNKNOWN)
            return
        if t == "for_in_statement":
            right = node.child_by_field_name("right")
            if right is not None:
                yield right
            for name, ty in self.loop_bindings(node).items():
                self.bind(name, ty)
            left = node.child_by_field_name("left")
            if left is not None and (node.child_by_field_name("kind") is None or left.type.endswith("_pattern")):
                yield left  # what is given a value, or default values, which may call
            body = node.child_by_field_name("body")
            if body is not None:
                yield body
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
                yield c

    def handed(self, function: Any) -> str | None:
        """The symbol of a function that a call gets with a text, ``app.get("/x", (c) => ...)``."""
        return self.m.handed.get((function.start_point.row + 1, function.start_point.column))

    def installed(self, function: Any) -> str | None:
        """The symbol of a function stored in a mutable binding, found by the position of its expression."""
        return self.m.assigned_functions.get((function.start_point.row + 1, function.start_point.column))

    def symbol_of(self, function: Any) -> str | None:
        """The graph node of a function: a declaration, a method, the variable or field that holds it, or the call that gets it."""
        if (handed := self.handed(function)) is not None:
            return handed
        if (assigned := self.installed(function)) is not None:
            return assigned
        named = function
        while named is not None and (named.type in _UNNAMED or named.type == "arguments" or handed_back(named) is not None):
            named = named.parent
        if named is None:
            return None
        if named.parent is not None and named.parent.type == "object":
            return self.m.members.get(_member_at(named))
        if (cls := self.cls()) is not None and cls.body is not None and cls.body == named.parent:
            static = _is_static(named)
            holder = cls.side("static" if static else "class").methods.get(_member_name(named))
            return self.tr.of_that_name(holder, static=static, written=any(child.type == "set" for child in named.children)) if holder else None
        name = named.child_by_field_name("name")
        return self.functions_at.get((named.start_point[0] + 1, member_key(name))) if name is not None else None  # also ``"on-save"() {}``

    def computed_name(self, node: Node) -> Iterator[Node]:
        """``[key(1)]() {}``: the name of a method is worked out when its class or object is made, so what it calls belongs to that."""
        name = node.child_by_field_name("name")
        if name is None or name.type != "computed_property_name":
            return
        made = self.cls() if node.parent is not None and node.parent.type == "class_body" else None
        holders = [made.node_id] if made is not None and made.node_id is not None else []
        self.holders += holders
        yield name
        if holders:
            self.holders.pop()

    def function(self, node: Node) -> Iterator[Node]:
        yield from self.computed_name(node)
        holder = self.symbol_of(node)
        if holder is not None:
            in_a_symbol = self.holders or self.m.component or any(self.tr.constant((self.m.path, name)) for name in self.building)
            declaration = node.parent
            by_its_name = node.type in ("function_declaration", "generator_function_declaration") or (
                declaration is not None
                and declaration.type == "variable_declarator"
                and (declaration.start_point.row + 1, declaration.start_point.column)
                not in self.m.mutable_functions.get(_text(declaration.child_by_field_name("name")), {})
            )
            installed = self.installed(node) is not None and not by_its_name  # ``exports.save = save`` names it at the export
            if (holder in self.m.installations and not by_its_name) or (in_a_symbol and (self.handed(node) is not None or installed)):
                self.hand_on(node, holder, installed=installed)
            self.holders.append(holder)
        try:
            yield from self._function(node)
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
        return {name: self.type_of_function(held, node) if held is not None else _UNKNOWN}

    def parameter_scope(self, node: Any) -> dict[str, Any]:
        """The names a function binds, with the types of its parameters: written, given by the call around it, or expected of it."""
        known = len(self.steps)
        scope = self._parameter_scope(node)
        self.forget(known)  # ``({ box, open = box.lid().open }) => ...``: ``box`` was not known yet
        return scope

    def _parameter_scope(self, node: Any) -> dict[str, Any]:
        scope: dict[str, Any] = {}
        expected: list[tuple[Module, Node | None]] | None = None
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
            if ty is None and i < len(hinted):
                ty = hinted[i]
            if ty is None and ann is None and names:
                if expected is None:
                    expected = self.tr.functions_of(self.expected(node))
                ty = _agreed([self.in_call(node, m, f, _parameter_type(f, i)) if f is not None else None for m, f in expected])
            for n in names:
                scope[n] = self.received(node, n, ty) if (ty and simple) else _UNKNOWN
            pattern = p.child_by_field_name("pattern") if p.type in ("required_parameter", "optional_parameter") else p
            if not simple and pattern is not None:
                fields = self.item_bindings(pattern, ty)
                if pattern.type == "object_pattern" and names.difference(fields):
                    passed = self.given_to_callback(node, i)
                    if passed is not None:
                        fields = {**self.destructured(pattern, passed), **fields}
                        ty = ty or passed
                self.apart[pattern.id] = ty
                scope.update(fields)
        body = node.child_by_field_name("body")
        ready_at: dict[str, int] = {}
        for n in _var_names(body, ready_at) if body is not None and body.type == "statement_block" else ():
            if n in scope:
                ready_at.pop(n, None)  # a var of the same name as a parameter keeps that binding
            scope.setdefault(n, _UNKNOWN)
        return _LocalScope(node, scope, ready_at) if ready_at else scope

    def given_to_callback(self, callback: Node, index: int) -> object:
        """When a signature leaves a destructured field unknown, follow the wrapper's calls of its formal callback."""
        arguments = callback.parent
        if arguments is None or arguments.type != "arguments" or (slot := self.place_in_call(callback)) is None:
            return None
        observed = []
        for m, function in self.callee_functions(arguments.parent):
            if function is None or not self.accepts(m, function, arguments):
                continue
            parameters = _parameters(function)
            if slot >= len(parameters):
                continue
            formal = parameters[slot].child_by_field_name("pattern") or parameters[slot]
            if formal.type != "identifier" or _assigned_in(m, function, _text(formal)):
                continue
            key = (m.path, function.start_byte, slot, index, "callback argument")
            observed.append(self.tr.worked_out(key, partial(self._sent_to_callback, m, function, formal, index)))
        return _agreed(observed)

    def _sent_to_callback(self, m: Module, function: Node, formal: Node, index: int) -> object:
        walker = self if m is self.m else _Walker(self.tr, m)
        values = []
        for place in self.tr.marks(m).places(_text(formal), function):
            if self.tr.scope_of(m, place) != function or (call := calling(place)) is None:
                continue
            given = _arguments(call)
            if index < len(given) and not any(arg.type == "spread_element" for arg in given[:index + 1]):
                values.append(walker.infer_there(given[index]))
        return _agreed(values)

    def in_call(self, node: Any, m: Module, function: Any, ann: Any) -> Any:
        """The type of the parameter that a signature gives a function where it is an argument of a call, or something in one: in
        ``each(shops, (x) => ...)`` with ``each<T extends Shop>(xs: T[], run: (x: T) => void)``, T is what ``shops`` has. Inside ``each`` it is
        what T extends, as it is for a function that has a T of its own. One that no call around says is not known, and all beside it is."""
        stands: dict[str, Any] = {}
        asked: dict[str, Any] = {}
        for name, (parameter, _) in _type_parameters_in(ann).items():
            owner = parameter.parent.parent
            is_inside = m is self.m and owner.start_byte <= node.start_byte < owner.end_byte
            if owner == function:
                bound = parameter.child_by_field_name("constraint")
                stands[name] = self.tr.ty_from_annotation(m, bound.named_children[0]) if bound is not None else None
            elif owner.type in _CALLED and not is_inside:
                stands[name], asked[name] = None, parameter
        at = node.parent
        while at is not None and asked:
            if at.type == "arguments":
                functions, around = [f for _, f in self.callee_functions(at.parent)], self.stands_around(at.parent)
                types: dict[int, Any] = {}
                for name, parameter in list(asked.items()):
                    if parameter.parent.parent in functions:
                        stands[name] = self.stands_for(at.parent, m, parameter, types, node)
                    elif name in around and around[name][0] == parameter:
                        stands[name] = around[name][1]
                    else:
                        continue
                    del asked[name]
            at = at.parent
        stands |= {name: self.at_least(m, parameter) for name, parameter in asked.items()}
        return self.tr.ty_in_call(m, ann, stands) if stands else self.tr.ty_from_annotation(m, ann)

    def stands_around(self, call: Any) -> dict[str, tuple[Any, Any]]:
        """What stands for the type parameters around a method that is called, where a call before gave its object: ``boxed(shop).each(...)``."""
        fn = _unwrap(self.callee(call)) if call.type != "new_expression" else None
        ot = self.infer(taken[0]) if fn is not None and (taken := _taken(fn)) is not None else None
        return ot[1].stands if ot is not None and ot[0] == "class" else {}

    def reading(self, call: Any) -> _InCall:
        """How a call reads what a signature says it returns. The type of each argument is found once, for all the overloads."""
        types: dict[int, Any] = {}

        def read(m: Module, function: Any, ann: Any, around: dict[str, Any]) -> Any:
            own = {name: p for name, (p, _) in _type_parameters_in(ann).items() if p.parent.parent == function}
            stands = {**around, **{name: self.stands_for(call, m, p, types) for name, p in own.items()}}
            return self.tr.ty_in_call(m, ann, stands) if stands else self.tr.ty_from_annotation(m, ann)

        return read

    def stands_for(self, call: Any, m: Module, parameter: Any, types: dict[int, Any], asking: Any = None) -> Any:
        """The type that a type parameter has in a call: the one that is written there, ``each<Shop>(...)``, that of each argument that says
        it, or else its default or what it extends. *types*: those of the arguments, as far as they are known; *asking*: the function whose
        own type hangs on it."""
        written, function = call.child_by_field_name("type_arguments"), parameter.parent.parent
        if written is not None:
            each = [p for p in parameter.parent.named_children if p.type != "comment"]
            given, index = [t for t in written.named_children if t.type != "comment"], [p.id for p in each].index(parameter.id)
            return self.tr.ty_from_annotation(self.m, given[index]) if index < len(given) else self.at_least(m, parameter)
        found: list[Any] = []
        for i, arg in enumerate(_arguments(call)):
            ann = _parameter_type(function, i)
            if _stands_in(parameter, ann):
                found += self.said_by(parameter, m, ann, arg, asking, (types, i))
        otherwise = parameter.child_by_field_name("value") or parameter.child_by_field_name("constraint")
        if found:  # ``(x: Shop) => ...`` says it too, by what it takes
            ty = _agreed([said for said in found if said is not _TAKES_IT])
        else:
            ty = self.tr.ty_from_annotation(m, otherwise.named_children[0]) if otherwise is not None else None
        return ty if ty not in (None, _UNKNOWN) else self.at_least(m, parameter)

    def at_least(self, m: Module, parameter: Any) -> Any:
        """What is known of a type parameter that nobody can read in a call: it is what it extends, or something that is more than that."""
        constraint = parameter.child_by_field_name("constraint")
        bound = self.tr.ty_from_annotation(m, constraint.named_children[0]) if constraint is not None else None
        return _agreed([bound, None]) if bound is not None else None

    def said_by(self, parameter: Any, m: Module, ann: Any, arg: Any, asking: Any, known: tuple[dict[int, Any], int] | None = None) -> list[Any]:
        """The types that an argument, or a part of one, says a type parameter has; None for one that nobody can read. *ann*: what is asked for
        in its place; *known*: where its own type is kept."""
        if arg.type == "spread_element":
            return [None]
        if arg.type in _FUNCTIONS or arg.type == "method_definition":  # what it gives back can say it, and what it asks for
            is_written = any(p.child_by_field_name("type") is not None for p in _parameters(arg))
            is_said = arg != asking and _is_given_back(ann, _text(parameter.child_by_field_name("name")))
            return [None] if is_said else [_TAKES_IT] if is_written else []
        is_asking = asking is not None and arg.start_byte <= asking.start_byte < arg.end_byte
        plain = _plain_type(ann)  # an object that is written here is read by its parts: a list in it is known now, and not later
        if not is_asking and (arg.type != "object" or plain is None or (plain.type == "type_identifier" and _stands_in(parameter, plain))):
            types, i = known if known is not None else ({}, 0)
            if i not in types:
                types[i] = self.at_once(arg)
            return [self.matched(parameter, m, ann, types[i])]
        if arg.type != "object":
            return []
        found: list[Any] = []
        shape = self.tr.ty_from_annotation(m, ann)
        for part in arg.named_children:
            if part.type == "comment":
                continue
            key, value = (part.child_by_field_name("key"), part.child_by_field_name("value")) if part.type == "pair" else (part, part)
            name = member_key(key.child_by_field_name("name") if part.type == "method_definition" else key) if part.type != "spread_element" else ""
            if not name or shape is None or shape[0] != "class":
                return [None]
            for c in self.tr._chain(shape[1], name):
                if name in c.typed:
                    asked = c.typed[name] if c.typed[name].type in _METHOD_SIGNATURES else c.typed[name].child_by_field_name("type")
                    found += self.said_by(parameter, c.module, asked, _unwrap(value), asking) if _stands_in(parameter, asked) else []
                    break
        return found

    def matched(self, parameter: Any, m: Module, ann: Any, ty: Any) -> Any:
        """What T is where a value of a type stands for ``T``, ``T[]``, ``Promise<T>``, ``{ items: T[] }`` or ``T | null``; None where nobody
        can say."""
        ann = _plain_type(ann)
        if ann is None or ty is None:
            return None
        if ann.type == "type_identifier":
            return ty if _stands_in(parameter, ann) else None
        if ann.type == "union_type":
            parts = [p for p in _ends_of(ann) if _stands_in(parameter, p)]
            return self.matched(parameter, m, parts[0], ty) if len(parts) == 1 and len(parts) == len(_with_members(ann)) else None
        if ann.type == "object_type":
            members = [p for p in ann.named_children if p.type != "comment" and _stands_in(parameter, p)]
            said = [
                self.matched(parameter, m, p.child_by_field_name("type"), self.member_ty(ty, member_key(p.child_by_field_name("name"))))
                if p.type == "property_signature"
                else None
                for p in members
            ]
            return _agreed(said) if None not in said else None
        how, inner = self.tr.holds(m, ann)
        return self.matched(parameter, m, inner, ty[1]) if how and ty[0] == how else None

    def _function(self, node: Node) -> Iterator[Node]:
        body, known = node.child_by_field_name("body"), len(self.steps)
        self.scopes += [self.own_name(node), self.parameter_scope(node)]
        self.functions += 1
        try:
            for p in _parameters(node):  # default values may call
                for c in p.named_children:
                    if c.type != "type_annotation":
                        yield c
            if body is not None:
                yield body
        finally:
            self.functions -= 1
            del self.scopes[-2:]
            self.forget(known)

    def destructured(self, pattern: Any, ty: Any, source: Node | None = None) -> dict[str, Any]:
        """The type each name receives when an object or array is taken apart, including exports of a required binding."""
        out: dict[str, Any] = {}
        if pattern is None:
            return out
        if pattern.type == "array_pattern":
            item = _agreed([o[1] if o[0] == "elem" else None for o in _options(ty)])
            if item is None:
                return out
            for part in pattern.named_children:
                if part.type == "identifier":
                    out[_text(part)] = item
                elif part.type in ("object_pattern", "array_pattern"):
                    out.update(self.destructured(part, item))
            return out
        if pattern.type != "object_pattern":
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
            if name is None or name.type not in ("identifier", "shorthand_property_identifier_pattern"):
                continue
            if (prop := _pattern_key(key)) is None:
                continue
            found = self.member_ty(ty, prop)
            if found is None and source is not None:
                found = self.tr.value_ty(self.required_export(source, ty, prop))
            if found == _ABSENT_MEMBER and other is not None:
                found = self.infer(other)
            elif _run_by_a_call(found) is not None and other is not None and (ty is None or ty[0] != "obj"):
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
            if (index := self.place_in_call(node)) is None:
                return []
            functions = [(m, f) for m, f in self.callee_functions(p.parent) if self.accepts(m, f, p)]
            types = [(m, _parameter_type(f, index) if f is not None else None) for m, f in functions]
            given = p.parent.child_by_field_name("type_arguments") is not None
            return [(m, None if given and _names_own_parameter(ann) else ann) for m, ann in types]
        if t == "return_statement" or (t == "arrow_function" and p.child_by_field_name("body") == node):
            while p is not None and p.type not in _FUNCTIONS:
                p = p.parent
            return self.expected_return(p, depth) if p is not None else []
        if t == "pair" or (node.type == "method_definition" and t == "object"):
            holder, key = (p.parent, p.child_by_field_name("key")) if t == "pair" else (p, node.child_by_field_name("name"))
            inside = (self.tr.declared_inside(m, ann, member_key(key)) for m, ann in self.expected(holder, depth + 1))
            return [found for found in inside if found is not None]
        if t == "array":
            inside = (self.tr.declared_inside(m, ann, None, node) for m, ann in self.expected(p, depth + 1))
            return [found for found in inside if found is not None]
        if t in _ASSIGNS and p.child_by_field_name("right") == node:
            return self.written_for(p.child_by_field_name("left"))
        return []

    def place_in_call(self, argument: Any) -> int | None:
        """Which one of a call's arguments this is. None behind a spread one, which may stand for any number."""
        around = argument.parent
        if around.id not in self.places:
            places = self.places[around.id] = {}
            for place, one in enumerate(_arguments(around.parent)):
                places[one.id] = place
                if one.type == "spread_element":
                    break
        return self.places[around.id].get(argument.id)

    def accepts(self, m: Module, function: Any, arguments: Any) -> bool:
        """Whether a function can take the arguments of a call. Each of them asks that."""
        if function is None:
            return True
        key = (arguments.id, m.path, function.start_byte)
        if key not in self.accepted:
            self.accepted[key] = _accepts(self.tr, m, function, _arguments(arguments.parent))
        return self.accepted[key]

    def written_for(self, place: Any) -> list[tuple[Module, Any]]:
        """The type that is written for a variable, for a field, or for a member of what one of these holds."""
        place = _unwrap(place)
        if place.type == "identifier":
            name, scope = _text(place), self.tr.scope_of(self.m, place)
            if scope is None:
                ann = self.m.variables.get(name, (None, None))[0]
            else:
                declarations = self.tr.variable(self.m, name, scope).declarations
                ann = next((d.child_by_field_name("type") for d in declarations if _names_one(d)), None)
            return [(self.m, ann)] if ann is not None else []
        taken = _taken(place)
        if taken is None and place.type != "subscript_expression":
            return []
        holder, name = taken if taken is not None else (place.child_by_field_name("object"), "")  # ``table[key]``: any entry
        if holder is None:
            return []
        if of_holder := self.written_for(holder):
            return [found for m, ann in of_holder if (found := self.tr.declared_inside(m, ann, name)) is not None]
        ot = self.infer(holder)
        for c in self.tr._chain(ot[1], name) if ot and ot[0] == "class" else ():
            how, ann = c.fields.get(name, ("", None))
            if how == "ann":
                return [(c.module, ann)]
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

    def callee_functions(self, call: Any) -> list[tuple[Module, Node | None]]:
        """The declarations of what a call or ``new`` calls: overloads when there are any, else the function itself."""
        if call.type == "new_expression":
            c = self.class_value(_unwrap(call.child_by_field_name("constructor")))
            return _overloads(c.module, c.functions.get("constructor", [])) if c is not None else []
        return self.functions_behind(_unwrap(self.callee(call)))

    def functions_behind(self, fn: Any) -> list[tuple[Module, Node | None]]:
        """The declarations of the function that an expression stands for: the callee of a call, or the name of a tag."""
        if fn is None:
            return []
        return self.functions_at_name(fn)

    def given_functions(self, value: Any) -> list[tuple[Module, Node | None]]:
        """The declarations of the function that an argument is, by what is written there or by its name."""
        return [(self.m, value)] if value.type in _FUNCTIONS else self.standing_at(value, lambda: self.functions_at_name(value))

    def functions_at_name(self, fn: Any) -> list[tuple[Module, Node | None]]:
        """The declarations of the function that ``f`` or ``a.f`` names."""
        if fn.type == "identifier":
            local = self.here(fn)
            if local is not None:
                return [self.function_of(local)] if local[0] == "function" else []
            return self.tr.functions_named(self.tr.bind_module_name(self.m, _text(fn)))
        if (taken := _taken(fn)) is None:
            return []
        receiver, prop = taken
        options = iter(_options(self.infer(receiver)))
        first = self.functions_at_member(next(options), prop)
        return first if first and all(self.functions_at_member(option, prop) == first for option in options) else []

    def functions_at_member(self, ot: Any, prop: str) -> list[tuple[Module, Node | None]]:
        if ot[0] == "ns":
            return self.tr.functions_named(self.tr.namespace_member(self.m, ot, prop))
        for c in self.tr._chain(ot[1].side(ot[0]), prop) if ot[0] in ("class", "static") else ():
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
        """The type of an expression. A chain, ``a.b().c().d()``, is gone through from its beginning, each step from the one before it, however long it
        is. A step is found once: each call of the chain asks for all before it, and so does each function that one of them is given."""
        if expr is None:
            return None
        if expr.id in self.steps:
            return self.steps[expr.id]
        steps, before = [expr], self.step_before(expr)
        if before is None:
            return self.infer_step(expr, depth)
        while before is not None and before.id not in self.steps:
            steps.append(before)
            before = self.step_before(before)
        for step in reversed(steps):
            self.steps[step.id] = self.infer_step(step, depth)
        found = self.steps[expr.id]
        if depth:  # so far inside another expression some of its parts are not looked at any more, see `infer_operand`
            for step in steps:
                self.steps.pop(step.id, None)
        return found

    def forget(self, known: int) -> None:
        """Lets the steps go that were found after the first *known* ones: where names come or go, those in them mean something else from here on."""
        while len(self.steps) > known:
            self.steps.popitem()

    def step_before(self, expr: Any) -> Any:
        """The expression that an expression goes on from: ``a.b()`` for ``a.b().c`` and for ``(a.b())``, ``a`` for ``await a`` and ``a[0]``."""
        if expr is None or expr.type in _READS:
            return None
        if expr.type == "call_expression":
            fn = self.callee(expr)
            taken = _taken(fn) if fn is not None else None
        elif expr.type in ("as_expression", "type_assertion"):
            value, cast = _cast(expr)
            return value if cast is None else None
        elif expr.type in _SAME_OR_AWAITED:
            return next(iter(expr.named_children), None)
        elif expr.type == "subscript_expression":
            return expr.child_by_field_name("object")
        else:
            taken = _taken(expr)
        return taken[0] if taken is not None else None

    def infer_step(self, expr: Any, depth: int) -> Any:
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
        said: set[tuple[bool, str]] = set()  # the same check again says nothing new
        for check in self.checks_seen(expr, path, checks):
            if (check.holds, _text(check.cls)) not in said:
                said.add((check.holds, _text(check.cls)))
                cls = self.class_value(check.cls)
                if cls is not None:
                    options = [] if ty is None else ty[1] if ty[0] == "one of" else [ty]
                    kept = [o for o in options if check.holds == (o[0] == "class" and self.tr.is_one(o[1], cls))]
                    if check.holds and (_ANYTHING in options or any(self.tr.leaves_room(o, cls) for o in options)):
                        kept = [*(kept if _ANYTHING not in options else []), ("class", cls)]
                    if not kept and check.holds:  # of a written type that is not read, one that is built on it may be meant
                        kept = [("class", cls), *([] if ty is not None or self.says_nothing(expr) else [_UNKNOWN])]
                    ty = _agreed(kept) if kept else ty
        return ty

    def checks_seen(self, expr: Node, path: tuple[str, ...], checks: Iterable[Check]) -> Iterator[Check]:
        """Use the shared binding and assignment boundaries for checks at this expression."""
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
        return (check for check in checks if use.sees(check))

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
        if taken is None or holder is None or holder[0] not in ("class", "static"):
            return None
        fields = ((c, *c.fields.get(taken[1], ("", None))) for c in self.tr._chain(holder[1].side(holder[0]), taken[1]))
        return next((_or_its_default(c, node) for c, how, node in fields if how == "ann"), None)

    def is_given(self, at: int, expr: Any) -> bool:
        """Whether an expression is part of the value that is written at a place: ``item = item.next()`` reads the one before."""
        node = self.m.tree.root_node.descendant_for_byte_range(at, at + 1)
        while node is not None and node.type != "assignment_expression":
            node = node.parent
        return node is not None and node.child_by_field_name("left").end_byte <= expr.start_byte < node.end_byte

    def infer_operand(self, expr: Any, depth: int) -> Any:
        """The type of an expression without an operator that the grammar puts inside it. *depth*: how many lists, objects and choices it stands in."""
        if expr is None or depth > 12:
            return None
        t = expr.type
        if t in _FUNCTIONS and (assigned := self.m.assigned_functions.get((expr.start_point.row + 1, expr.start_point.column))) is not None:
            return self.type_of_function(assigned, expr)
        if t in ("as_expression", "type_assertion"):
            value, cast = _cast(expr)
            return self.infer(value, depth + 1) if cast is None else self.tr.ty_from_annotation(self.m, cast)
        if t == "assignment_expression":  # is what it sets
            return self.infer(expr.child_by_field_name("right"), depth + 1)
        if t == "satisfies_expression":  # checks the value against a type and leaves its own
            return self.infer(next(iter(expr.named_children), None), depth + 1)
        if t in ("non_null_expression", "parenthesized_expression"):
            return self.infer(next(iter(expr.named_children), None), depth + 1)
        if t == "await_expression":
            value = next(iter(expr.named_children), None)
            ty = self.infer(value, depth + 1)
            options = ty[1] if ty and ty[0] == "one of" else [ty]
            awaited = _agreed([o[1] if o and o[0] == "promise" else None if o and o[0] == "package" else o for o in options])
            if self.tr._described_members and all(o[0] == "unknown" for o in _options(awaited)):
                return self._described_await(value) or awaited
            return awaited
        if t == "this":
            return self.this_ty(expr)
        if t == "super":
            base = self.tr.base_of(c) if (c := self.cls()) is not None else None
            return (_side_of(expr), base) if base is not None else None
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
                    if name == "Map" and len(args) == 2:
                        return "map", inner, self.tr.ty_from_annotation(self.m, args[0])
                    return (("map" if name in builtin.MAPS else "elem"), inner) if inner else None
                return None
            c = self.class_value(ctor)
            if c is None:
                made = self.tr.whole_of(self.infer(ctor, depth + 1))
                if made is not None and made[0] == "one of" and any(option[0] == "static" for option in made[1]):
                    return _agreed([("class", option[1]) if option[0] == "static" else None for option in made[1]])
                if not made or made[0] != "package":
                    obj = self.tr.prototype_value(made)
                    if obj is not None:
                        location = _object_location(obj)
                        module = obj[1].module if obj[0] == "class" else None
                        if location is not None:
                            module = self.tr.module(location[0])
                        if module is not None and (module.installations or b"inherits" in module.source):
                            return "obj", (self.m.path, expr.start_byte), {}, obj
                    return None
                return ("package", made[1], _FURTHER if len(made) > 3 or made[2] == _FURTHER else f"new {made[2]}()")
            instance: tuple = ("class", c)
            if not self.m.typed and self.m.installations:
                instance = (*instance, None, ((self.m.path, expr.start_byte),))
            made = self.tr.whole_of(self.infer(ctor, depth + 1)) if c.module is not self.m else None
            if made is not None and _preferred_class(made) is not None:
                return ("one of", [("class", option[1]) if option[0] == "static" else _UNKNOWN for option in made[1]], None, instance)
            return instance
        if (taken := _taken(expr)) is not None:
            receiver, prop = taken
            if (own := self.tr.own_commonjs_read(self.m, expr)) is not None:
                return own
            ot = self.infer(receiver, depth + 1)
            if ot and ot[0] in ("elem", "map") and t == "subscript_expression":
                return ot[1]
            if (required := self.required_export(receiver, ot, prop)) is not None:
                return self.tr.value_ty(required)
            if (replacement := self.prototype_member(ot, prop, expr)) and self.member(ot, prop)[0] == self.declared_method(ot, prop)[0]:
                return ("held", replacement)
            return self.member_ty(ot, prop) or (self.tr.entry_ty(ot) if ot and ot[0] == "class" else None)
        if t == "object":
            return ("obj", (self.m.path, expr.start_byte), self.tr.object_members(self.m, expr, lambda v: self.tr.seen_by_all(self.m, self.infer(v, depth + 1))))
        if t == "array":
            return self.items(expr, depth)
        if t == "class":
            info = self.tr.class_info(self.m, expr)
            return ("static", info) if info is not None else None
        if t == "subscript_expression":
            ty = self.infer(expr.child_by_field_name("object"), depth + 1)
            index = expr.child_by_field_name("index")
            if ty and ty[0] == "tuple" and index is not None and index.type == "number":
                return self.member_ty(ty, _text(index))
            return self.tr.entry_ty(ty)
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

    def with_member(self, ot: Any, prop: str) -> list[Any]:
        """The types of ``A | B`` that can have the member: who uses it has made sure that the value is one of these. One with an index
        signature, ``{ [name: string]: T }``, can have any. In JavaScript nobody has made sure, and ``B.prototype.open = ...`` may give it."""
        any_name = lambda c: any(k.entries is not None for k in self.tr._chain(c, ""))  # noqa: E731
        has = [o[0] != "class" or self.tr._ways(o[1], prop) != [] or any_name(o[1]) for o in ot[1]]
        return [o if known else _UNKNOWN for o, known in zip(ot[1], has, strict=True) if known or not self.m.typed]

    def at_once(self, value: Any) -> Any:
        """The type of an argument as it is when the call begins, also of a list that is written there: ``each([new Shop()], ...)``."""
        written = _unwrap(value)
        return self.items(written, 0, at_once=True) if written is not None and written.type == "array" else self.infer(value)

    def items(self, values: Any, depth: int, *, at_once: bool = False) -> Any:
        """The type of a written list, by its parts: where it is used on the spot, ``[...all.values()].map((shop) => shop.save())``, where a
        function gives it back, and in a variable, for which `with_added` knows what else is put into it. None for any other: code that is not
        seen from here may put more into it, but not before the call that gets it (*at_once*)."""
        around = values.parent
        while around is not None and around.type in ("parenthesized_expression", "spread_element", "array"):
            around = around.parent
        is_kept = around is not None and around.type == "variable_declarator" and around.child_by_field_name("name").type == "identifier"
        if not is_kept and not at_once and (around is None or around.type not in _SEES_A_LIST):
            return None
        types: list[Any] = []
        for part in values.named_children:
            if part.type == "spread_element":
                ty = self.infer(part.named_children[0], depth + 1)
                types.append(_agreed([_array_item(option) for option in _options(ty)]))
            elif part.type != "comment":
                types.append(self.infer(part, depth + 1))
        ty = _agreed(types) if types else _NOTHING
        listed = ("elem", ty) if ty is not None and (is_kept or ty != _NOTHING) else None
        return listed if values.parent.type != "array" else self.tr.seen_by_all(self.m, listed)  # whoever has the outer list has this one

    def imported_member_writes(self, ot: Any, prop: str) -> list[str]:
        """Installations in this file that refer to an imported object's own identity."""
        if not self.m.installations or ot is None:
            return []
        found = []
        for receiver in _options(ot):
            if receiver[0] == "ns":
                receiver = self.tr.commonjs_value(receiver[1])
            if (location := _object_location(receiver)) is not None and location[0] != self.m.path:
                found.extend(self.tr.member_writes(self.m).get(("object", *location, prop), ()))
        return found

    def written_commonjs_member(self, obj: Any, prop: str, *, exporting: bool = False) -> tuple | None:
        """A single known write supplies the key on the object of a required module."""
        declared = self.tr.object_literal(obj)
        if declared is None or (declared[0] is self.m and not exporting) or self.tr.whole_export(declared[0]) is None:
            return None
        at, literal = declared
        given = self.tr.requests.changes.given(at, literal, prop)
        if len(given) != 1:
            return None
        source, value = given[0]
        value = _unwrap(value)
        if value is None or value.type != "identifier" or self.tr.scope_of(source, value) is not None:
            return None
        name = _text(value)
        if name in source.assigned or (None, name) in self.tr.block_function_bindings(source):
            return None
        return self.tr.bind_module_name(source, name)

    def from_namespace_value(self, module: Module, name: str, read: Callable[[tuple | None], _NamespaceUse]) -> _NamespaceUse | None:
        """Read a member of the whole export without revisiting it through its own namespace."""
        key = (self.m.path, module.path, name)
        active = self.tr._namespace_members_in_hand
        if key in active:
            return None
        active.add(key)
        try:
            return read(self.tr.commonjs_value(module))
        finally:
            active.remove(key)

    def member_ty(self, ot: Any, prop: str) -> Any:
        """The type of a member of a value of this type; ``("held", function)`` for a member that is a function."""
        prior = self._member_ty(ot, prop)
        if writes := self.imported_member_writes(ot, prop):
            return _agreed([prior, *(("held", symbol) for symbol in writes), _UNKNOWN])
        return prior

    def _member_ty(self, ot: Any, prop: str) -> Any:
        if ot is None:
            return None
        if ot[0] == "one of":
            return _agreed([self.member_ty(o, prop) for o in _in_one_way(self.with_member(ot, prop))])
        if ot[0] == "ns":
            bound = self.tr.namespace_member(self.m, ot, prop)
            value = self.tr.value_ty(bound)
            return (
                value
                if value not in (None, _UNKNOWN)
                else self.from_namespace_value(ot[1], prop, lambda whole: self.member_ty(whole, prop))
            )
        if ot[0] == "package":
            return _then(ot, prop)
        if ot[0] == "tuple" and prop.isascii() and prop.isdecimal() and len(prop) <= len(str(len(ot[1]))):
            index = int(prop)
            return ot[1][index] if str(index) == prop and index < len(ot[1]) else None
        if (exported := self.tr.exported_member_value(ot, prop, consumer=self.m, explicit_only=ot[0] == "obj")) is not None:
            return exported
        if prop == "prototype" and ot[0] in ("static", "held", "function"):
            return self.tr.prototype_value(ot)
        if not self.m.typed:
            written = self.tr.field_ty(ot[1].side(ot[0]), prop) if ot[0] in ("class", "static") else None
            if (written is None or written == _UNKNOWN) and (value := self.tr.installed_object(ot, prop)) is not None:
                return value
        installed = self.tr.installed(ot, prop)
        if installed and (declared := self.declared_method(ot, prop)[0]) is not None:
            installed = [constructor] if (constructor := self.constructor_member(ot, installed, declared)) else []
        if installed:
            uncertain = len(_instance_sites(ot)) > 1 or any(not self.tr.certain_installation(symbol) for symbol in installed)
            options = [("held", symbol) for symbol in installed]
            return _agreed([*options, _UNKNOWN] if uncertain else options)
        if ot[0] == "obj" and isinstance(value := ot[2].get(prop), (str, tuple)):
            return ("held", value) if isinstance(value, str) else value
        if ot[0] == "obj":
            if (written := self.written_commonjs_member(ot, prop)) is not None:
                return self.tr.value_ty(written)
            if len(ot) > 3:
                inherited = self.member_ty(ot[3], prop)
                if inherited is not None:
                    return inherited
            if (exported := self.tr.exported_member_value(ot, prop, consumer=self.m)) is not None:
                return exported
        held = self.member(ot, prop)[0] if ot[0] in ("class", "static", "obj") else None
        declared = self.tr.field_ty(ot[1].side(ot[0]), prop) if ot[0] in ("class", "static") else None
        if declared is None:
            return ("held", held) if held is not None else None
        is_run = held is not None and declared[0] in ("class", "one of") and self.tr.kind_of(held)[1] is None
        return (*declared[:2], held) if is_run else declared  # ``make: Type | Function``: it has members, and can be called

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

    def description_at(self, value: Node | None, *, include_external_literal: bool = False) -> ClassInfo | None:
        """The described object itself when this use names its stable declaration."""
        ref = head = _unwrap(value)
        while head is not None and head.type == "member_expression":
            head = _unwrap(head.child_by_field_name("object"))
        if head is None or head.type != "identifier" or self.tr.scope_of(self.m, head) is not None:
            return None
        bound = self.tr.bind_reference(self.m, ref)
        if bound is None or (description := self.tr._description(bound, include_external_literal=include_external_literal)) is None:
            return None
        _, at, name = bound
        root_name = _text(head)
        return description if (
            self.tr.flow(at, name, at.tree.root_node) is None
            and self.tr.flow(self.m, root_name, self.m.tree.root_node) is None
        ) else None

    def possible_result_fields(self, value: Node, name: str, *, called: bool = False) -> dict[str, float]:
        """Keys an opaque external result may expose, only for field-read evidence."""
        if name not in self.tr.described_keys and name not in self.tr._external_keys:
            return {}
        found = {}
        for info in self._result_descriptions(value, set()):
            field_id = info.declared.get((name, False))
            if field_id is None:
                continue
            field = self.tr._external_fields.get(field_id) or self.tr.graph.get_node(field_id)
            if field is not None and (not called or ((field.metadata or {}).get("typescript") or {}).get(CALLABLE_VALUE)):
                found[field_id] = MAY_RUN
        return found

    def _result_descriptions(self, value: Node | None, seen: set[int]) -> Iterator[ClassInfo]:
        if value is None or any(option[0] not in ("unknown", "package") for option in _options(self.infer(value))):
            return
        value = _unwrap(value)
        if value is None or value.id in seen or len(seen) >= _MAX_OPEN:
            return
        seen.add(value.id)
        if value.type == "call_expression":
            origin = self.origin(value)
            if origin is not None and origin[0]:
                for arg in _arguments(value):
                    if (info := self.description_at(arg, include_external_literal=True)) is not None:
                        yield info
            return
        if value.type != "identifier":
            return
        scope = self.tr.scope_of(self.m, value) or self.m.tree.root_node
        flow = self.tr.variable(self.m, _text(value), scope)
        held = flow.at(value) or ()
        for source in sorted(held, key=lambda read: read.node.start_byte if read.node is not None else -1):
            if source.node is None:
                continue
            if source.how == "declared" and (name := source.node.child_by_field_name("name")) is not None and name.type == "identifier":
                given = source.node.child_by_field_name("value")
            elif source.how == "set":
                given = source.node
            else:
                continue
            if given is not None:
                yield from self.standing_at(given, lambda given=given: list(self._result_descriptions(given, seen)))

    def _described_rows(self, value: Node | None) -> tuple | None:
        descriptions = self._descriptions_in_chain(value)
        return ("elem", _agreed([None, *(("class", each) for each in descriptions)])) if descriptions else None

    def _described_await(self, value: Node | None) -> tuple | None:
        """Carry field provenance from a query or from the exact body of a call the code awaits."""
        if (rows := self._described_rows(value)) is not None:
            return rows
        call = _unwrap(value)
        if call is None or call.type != "call_expression":
            return None
        callee = self.callee(call)
        if callee is None or callee.type != "member_expression":
            return None
        prop = _text(callee.child_by_field_name("property"))
        receiver = self.infer(callee.child_by_field_name("object"))
        args = _arguments(call)
        if receiver is not None and receiver[0] == "obj":
            target, _ = self.member(receiver, prop)
            declared = self.tr.function_of_symbol(target) if target is not None else None
            returned = self.tr.returned([declared], args, read=self.reading(call)) if declared is not None else None
        elif prop == "transaction" and self.member(receiver, prop)[0] is None and not self.callee_functions(call):
            returned = self.tr.given_back(self.m, args[0]) if args and args[0].type in _FUNCTIONS else None
        else:
            return None
        awaited = _agreed(_awaited(returned))
        if any(o[0] == "class" and self.tr.has_described_fields(o[1]) for o in _options(awaited)):
            return awaited
        return None

    def _descriptions_in_chain(self, value: Node | None) -> list[ClassInfo]:
        """Descriptions explicitly passed into the calls that make up a receiver chain."""
        seen: dict[ClassInfo, None] = {}
        call = _unwrap(value)
        steps = 0
        while call is not None and call.type == "call_expression" and steps < _MAX_CHAIN:
            callee = self.callee(call)
            if callee is None or callee.type != "member_expression":
                break
            receiver = self.infer(callee.child_by_field_name("object"))
            if (receiver is not None and receiver[0] == "obj") or self.callee_functions(call):
                return []
            prop = _text(callee.child_by_field_name("property"))
            if prop in builtin.PROMISE_SAME or prop in ("then", "catch"):
                break
            steps += 1
            for argument in _arguments(call):
                if (description := self.description_at(argument)) is not None:
                    seen.setdefault(description, None)
            call = _unwrap(callee.child_by_field_name("object"))
        return list(seen) if steps > 1 else []

    def _described_setter(self, literal: Node) -> tuple | None:
        """What keys a literal supplies to a described chain's values or set call."""
        value = literal
        while value.parent is not None and value.parent.type in ("parenthesized_expression", "as_expression", "satisfies_expression", "array"):
            value = value.parent
        around = value.parent
        call = around.parent if around is not None and around.type == "arguments" else None
        callee = self.callee(call) if call is not None and call.type == "call_expression" else None
        prop = callee.child_by_field_name("property") if callee is not None and callee.type == "member_expression" else None
        if _text(prop) not in ("values", "set"):
            return None
        descriptions = self._descriptions_in_chain(call)
        return _agreed([None, ("class", descriptions[0])]) if len(descriptions) == 1 else None

    def said_of(self, literal: Any) -> list[Any]:
        """The types that are written for the place an object literal stands in, None for one that cannot be read."""
        found = []
        for m, ann in self.expected(literal):
            # In ``put(element, { x: 1 })`` of ``put<T extends Line | Arrow>(element: T, extra: Partial<T>)`` T is what the element is, and where nobody
            # can read that it is one of these, or more than that.
            asked = self.tr.parameters_with_members(m, ann).values()
            told = {_text(p.child_by_field_name("name")): self.told_beside(literal, m, p) for p in asked}
            ty = self.tr.ty_in_call(m, ann, told) if told and None not in told.values() else None
            ways = [option[1] for option in _options(ty) if option[0] == "class"] if ty is not None else []
            if len(ways) < len(_options(ty)) or not all(any(self.tr._ways(c, name) for c in ways) for name in _keys_of(literal)):  # a part is not known
                ty = self.tr.ty_from_annotation(m, ann)
                if asked and (others := self.tr.parts_without(m, ann)) is not None:  # ``T & { gone: 1 }``: a T that nobody can read may declare all of it
                    has = lambda one, name: all(o[0] == "class" and self.tr._ways(o[1], name) for o in _options(one))  # noqa: E731
                    sure = {name for name in _keys_of(literal) if any(one is not None and has(one, name) for one in others)}
                    found.append((OWN, frozenset(sure), "all but these"))
                ty = _agreed([ty, MORE]) if ty is not None and asked else ty
            own = {name for one in told.values() if one is not None for option in _options(one) if option[0] == "obj" for name in option[2]}
            found += [ty, (OWN, frozenset(own))] if own else [ty]  # ``const box = { ...made(), size: 1 }; put(box, { size: 2 })``: that of the box
        if self.tr._described_members and not any(found) and (description := self._described_setter(literal)) is not None:
            found.append(description)
        return found

    def told_beside(self, literal: Any, m: Module, parameter: Any) -> Any:
        """What a type parameter stands for in the call that an object literal is written in, by the other arguments, or by the object that has the
        method, ``new Store<Shop>().set({ .. })``. Where none of them says it, it is what it extends; None where one does that nobody can read."""
        at = literal
        while (at := at.parent) is not None and at.type in _HANDS_ON:
            if at.type != "arguments":
                continue
            call, function = at.parent, parameter.parent.parent
            if any(other is m and f == function for other, f in self.callee_functions(call)):
                if call.child_by_field_name("type_arguments") is not None:  # ``put<Arrow>(...)``
                    return self.stands_for(call, m, parameter, {}, literal)
                said = list[Any]()
                for index, argument in enumerate(_arguments(call)):
                    ann = _parameter_type(function, index)
                    if argument.start_byte <= literal.start_byte < argument.end_byte:
                        if (asked := _plain_type(ann)) is not None and asked.type == "type_identifier" and _type_parameter(asked) == parameter:
                            return None  # ``put({ size: 1 })`` for a ``T``: it is this very object
                    elif _says(parameter, ann):
                        said += self.said_by(parameter, m, ann, argument, literal)
                said = [ty for ty in said if ty is not _TAKES_IT]
                constraint = parameter.child_by_field_name("constraint")
                if not said:
                    return self.tr.ty_from_annotation(m, constraint.named_children[0]) if constraint is not None else None
                is_read = all(ty == said[0] for ty in said) and all(option[0] in ("class", "obj") for option in _options(said[0]))
                return said[0] if is_read else None  # which one of two TypeScript takes hangs on how each of them is asked for
            if (around := self.stands_around(call).get(_text(parameter.child_by_field_name("name")))) is not None and around[0] == parameter:
                return around[1]
        return None

    def said_of_this(self, this: Any) -> list[Any]:
        """The same for ``this`` in a method of such a literal."""
        literal = _whose_this(this)[1]
        return self.said_of(literal) if literal is not None else []

    def this_ty(self, this: Any) -> Any:
        """The type of ``this``: the object literal whose method it stands in, or the class."""
        function, obj = _whose_this(this)
        if (written := _this_parameter(function)) is not None:  # ``function f(this: Shop)``
            return self.tr.ty_from_annotation(self.m, written)
        if obj is None:
            if function.type in ("function_declaration", "function_expression", "generator_function", "generator_function_declaration"):
                given = self.given_this(function)  # what calls it decides
                if given is not None:
                    return self.infer(given)
                if (symbol := self.symbol_of(function)) is not None and self.m.installations:
                    self.tr.member_writes(self.m)
                    return _agreed(self.m.installed_receivers.get(symbol, []))
                return None
            c = self.cls()
            if self.called_on is not None and c is self.called_on[0]:
                c = self.called_on[1]
            return (_side_of(this), c) if c is not None else None
        ty = self.tr.worked_out(
            ("this_members", self.m.path, obj.start_byte),
            lambda: ("obj", (self.m.path, obj.start_byte), self.tr.object_members(self.m, obj)),
        )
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

    def hand_in(self, ot: Any, prop: str, args: list[Any]) -> Any:
        """The function that a method of a list, a map or a promise is given, ``list.map((item) => ...)``, once it is noted what it gets."""
        if ot and ot[0] == "tuple":
            ot = "elem", _array_item(ot)
        held = (
            {"elem": builtin.ARRAY_CALLBACKS, "map": builtin.MAP_CALLBACKS, "promise": builtin.PROMISE_CALLBACKS}.get(ot[0], ())
            if ot
            else ()
        )
        function = next((a for a in args if a.type in _FUNCTIONS), None) if prop in held else None
        if function is not None and (ot[0] != "promise" or function == args[0]):  # the second one of ``then`` gets the error
            self.pending[(function.start_byte, function.end_byte)] = [_agreed(_awaited(ot)) if ot[0] == "promise" else ot[1]]
        return function

    def handed_back(self, function: Any) -> Any:
        """The type of ``item.shop`` in ``(item) => item.shop``, with what `hand_in` noted; None for a function with a body in braces, whose
        own names are not known here."""
        body = function.child_by_field_name("body") if function is not None else None
        if body is None or body.type == "statement_block":
            return None
        self.scopes.append(self.parameter_scope(function))
        known = len(self.steps)
        try:
            return self.infer(body)
        finally:
            self.forget(known)
            self.scopes.pop()

    def call_result(self, call: Any, depth: int) -> Any:
        """What a call gives. A class that extends what the function was given stands on that."""
        ty = self._call_result(call, depth)
        fields = self._initialized_fields(call) if not self.m.typed and self.tr.has_nested_installations else {}
        if fields and ty is not None:
            fields = {name: field for name, field in fields.items() if self.member_ty(ty, name) in (None, _UNKNOWN)}
        if fields:
            value = ("obj", (self.m.path, call.start_byte), fields)
            return (*value, ty) if ty is not None else value
        if ty is None or ty[0] != "static" or (index := self.tr.base_parameter(ty[1])) is None:
            return ty
        args = _arguments(call)
        base = self.tr.whole_of(self.infer(args[index], depth + 1)) if index < len(args) else None
        return ("static", self.tr.on_base(ty[1], base[1])) if base is not None and base[0] == "static" else ty

    def _initialized_fields(self, call: Node) -> dict[str, Any]:
        callee = _unwrap(self.callee(call))
        if callee is None or callee.type not in (*_FUNCTIONS, "identifier", "call_expression"):
            return {}
        args = _arguments(call)
        if not any(
            (value := _unwrap(arg)) is not None
            and (value.type == "call_expression" or (self.m.installations and value.type in _FUNCTIONS))
            for arg in args
        ):
            return {}
        return self.tr.worked_out(
            ("initializer_call", self.m.path, call.start_byte),
            lambda: self._fields_from_initializer(callee, args),
        ) or {}

    def _fields_from_initializer(self, callee: Node, args: list[Node]) -> dict[str, Any] | None:
        factory = self.tr.callable_value(self.m, callee)
        if factory is None:
            return None
        at, function = factory
        shape = self.tr.initializer_result(at, function)
        if shape is None or shape[0] >= len(args):
            return None
        value = _unwrap(args[shape[0]])
        if value is None or value.type not in (*_FUNCTIONS, "call_expression"):
            return None
        initializer = self.tr.callable_value(self.m, value)
        if initializer is None:
            return None
        source, implementation = initializer
        if implementation.start_byte not in source.nested_installation_scopes:
            return None
        return self.tr.worked_out(
            ("initializer_members", source.path, implementation.start_byte, shape[1]),
            lambda: self.tr.initializer_members(source, implementation, shape[1]),
        )

    def _call_result(self, call: Any, depth: int) -> Any:
        fn = self.callee(call)
        if fn is None:
            return None
        if (function := handed_back(call)) is not None:
            return self.infer(function, depth + 1)
        if _is_require(call) and (required := self.tr.whole_module(self.m, call)) is not None:
            return self.tr.value_ty(required)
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
        if not self.m.typed and self.tr.of_library(self.m, fn) == "Object.create":
            base = self.infer(args[0], depth + 1) if args else None
            if self.m.installations or (base is not None and base[0] in ("obj", "ns")):
                value = "obj", (self.m.path, call.start_byte), {}
                return (*value, base) if base is not None else value
        if fn.type == "identifier":
            local = self.here(fn)
            if local is not None:
                if local[0] == "ns" and len(local) > 2:
                    return self.tr.return_ty(self.tr.required_value(local), args, self.reading(call))
                if local[0] == "package":
                    return _then(local, "()")
                if local[0] not in ("function", "held", "one of"):
                    return None
                read = self.reading(call)
                results = []
                for option in _options(local):
                    functions: list[tuple[Module, Node | None]]
                    if option[0] == "function":
                        functions = [self.function_of(option)]
                    elif option[0] == "held":
                        functions = self.tr.held_functions(option[1])
                    else:
                        functions = []
                    results.append(self.tr.returned(functions, args, read=read))
                return _agreed(results)
            name = _text(fn)
            bound = self.tr.bind_module_name(self.m, name)
            if name in self.m.required and name not in self.m.assigned:
                bound = self.tr.required_value(bound)
            ty = self.tr.return_ty(bound, args, self.reading(call))
            if (ty is None or ty is _UNKNOWN) and args and (index := self.tr.constructor_argument(bound)) is not None and index < len(args):
                if not any(arg.type == "spread_element" for arg in args[:index + 1]):
                    origin = self.infer(args[index], depth + 1)
                    if origin is not None and origin[0] == "class":
                        return origin
            return ty
        if (taken := _taken(fn)) is not None:
            receiver, prop = taken
            ot = self.infer(receiver, depth + 1)
            read = self.reading(call)
            if (replacement := self.prototype_member(ot, prop, call)) and self.member(ot, prop)[0] == self.declared_method(ot, prop)[0]:
                module = self.tr.module(replacement.rsplit(":", 2)[0])
                if module is not None and (body := self.tr.installed_body(module, replacement)) is not None:
                    return self.tr.returned([(module, body)], args, read=read)
                return None
            ty = self.returned_by_member(ot, prop, args, read)
            if self.tr._described_members and all(o[0] in ("unknown", "package") for o in _options(ty)):
                if prop == "then" and (rows := self._described_rows(receiver)) is not None:
                    return self.returned_by_member(("promise", rows), prop, args, read)
                if prop == "parse" and ty is not None and (description := self.description_at(receiver)) is not None:
                    return _agreed([("class", description), ty])
            return ty
        return None

    def returned_by_member(self, ot: Any, prop: str, args: list[Any], read: _InCall | None = None) -> Any:
        """What a call of a member of a value of this type returns."""
        if ot and ot[0] == "tuple":
            ot = "elem", _array_item(ot)
        if ot is not None:
            if ot[0] == "one of":
                return _agreed([self.returned_by_member(o, prop, args, read) for o in _in_one_way(self.with_member(ot, prop))])
            if ot[0] in ("class", "static"):
                if (result := self.tr.method_return(ot[1].side(ot[0]), prop, args, read)) is not None:
                    return result
            if ot[0] == "ns":
                bound = self.tr.namespace_member(self.m, ot, prop)
                return (
                    self.tr.return_ty(bound, args, read)
                    if bound is not None
                    else self.from_namespace_value(ot[1], prop, lambda whole: self.returned_by_member(whole, prop, args, read))
                )
            if (symbol := self.member(ot, prop)[0]) is not None:
                module = self.tr.modules.get(symbol.rsplit(":", 2)[0])
                if module is not None and (body := self.tr.installed_body(module, symbol)) is not None:
                    return self.tr.returned([(module, body)], args, read=read)
            if ot[0] == "obj" and len(ot) > 3 and prop not in ot[2] and not self.tr.installed(ot, prop):
                return self.returned_by_member(ot[3], prop, args, read)
            if ot[0] == "package":
                return _then(_then(ot, prop), "()")
            if (ot[0], prop) in (("elem", "map"), ("promise", "then")):
                function = self.hand_in(ot, prop, args)
                given = _agreed(_awaited(self.handed_back(function))) if function is not None else None
                if ot[0] == "promise" and len(args) > 1:
                    given = _agreed([given, *self.given_instead(args[1])])
                return (ot[0], given) if given is not None else None
            if ot[0] == "promise" and prop == "catch" and args:
                return ("promise", _agreed([ot[1], *self.given_instead(args[0])]))
            if ot[0] == "promise":
                return ot if prop in builtin.PROMISE_SAME else None
            if ot[0] == "elem" and prop in builtin.ARRAY_JOINS and not self.m.typed:  # TypeScript lets only what fits come to it
                return (
                    "elem",
                    _agreed([ot[1], *(ty for arg in args[builtin.ARRAY_JOINS[prop]] for ty in [self.come_to(arg, prop == "concat")])]),
                )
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

    def given_instead(self, handler: Any) -> list[Any]:
        """What a promise that fails is fulfilled with after ``catch(handler)``: what the function gives back, None where nobody knows it."""
        found: list[Any] = []
        for m, f in self.given_functions(_unwrap(handler)) or [(self.m, None)]:
            if f is None or m is not self.m or f.child_by_field_name("return_type") is not None:
                found += _awaited(self.tr.given_back(m, f))
            elif not any(value is not None for value in returned_by(f)):
                found.append(_NOTHING)  # it throws, or gives back nothing
            else:
                found += _awaited(self.given_back(f))
        return found

    def come_to(self, arg: Any, is_opened: bool) -> Any:
        """The type of what an argument adds to a list: with *is_opened* the elements of a list, as for ``concat``."""

        def inside(ty: Any) -> Any:
            return ty[1] if ty is not None and ty[0] == "elem" else None

        if arg.type == "spread_element":
            each = inside(self.at_once(arg.named_children[0]))
            return _agreed([inside(option) if option[0] == "elem" else option for option in _options(each)]) if is_opened and each else each
        ty = self.at_once(arg)
        return inside(ty) if is_opened and ty is not None and ty[0] == "elem" else ty

    def class_value(self, ref: Any) -> ClassInfo | None:
        """The class a value expression (`C`, `ns.C`) names, honouring local shadowing."""
        if ref is None:
            return None
        if ref.type == "identifier":
            local = self.here(ref)
            if local is not None:
                whole = self.tr.whole_of(local)
                chosen = _preferred_class(whole) or whole
                return chosen[1] if chosen is not None and chosen[0] == "static" else None
            c = self.tr.class_named(self.m, ref)
            if c is not None and c.node_id is not None:
                self.node_of(self.tr.bind_module_name(self.m, _text(ref)))  # notes a second name
            if c is not None:
                return c
        if ref.type not in _GIVES_A_CLASS:
            return None
        ty = self.tr.whole_of(self.infer(ref))
        chosen = _preferred_class(ty) or ty
        return chosen[1] if chosen is not None and chosen[0] == "static" else None

    # -- sites -----------------------------------------------------------------------------------------------------

    def type_of_receiver(self, obj: Any) -> Any:
        """The type of ``a`` in ``a.name``. The questions that one place asks one after the other all begin with it."""
        if obj is None:
            return None
        if self.receiver is None or self.receiver[0] != extent(obj):
            self.receiver = extent(obj), self.infer(obj)
        return self.receiver[1]

    def _resolved(self, fn: Any, *, required: tuple | None = _UNASKED) -> tuple[str | None, str]:
        """Graph node and tier a callee expression names: a function, constant or class at module level."""
        self.names, self.typed_names = [], []
        if fn.type == "identifier":
            name = _text(fn)
            if (binding := self.mutable_local(fn, name)) is not None:
                return binding, "same_file"
            local = self.here(fn)
            if local is not None:
                local = self.tr.whole_of(local) or local
                if local[0] == "function":
                    return local[1], "same_file"
                if local[0] == "static":
                    return local[1].node_id, "same_file"
                if (run := _run_by_a_call(local)) is not None:
                    return run, "receiver_method"
                self.tr.stats["skip:local"] += 1
                return None, ""
            bound = self.tr.bind_module_name(self.m, name)
            if name in self.m.required and name not in self.m.assigned:
                bound = self.tr.required_value(bound)
            node, tier = self.node_of(bound)
            symbol = self.tr.graph.get_node(node) if node is not None else None
            if symbol is None or (symbol.kind == NodeKind.CONSTANT and MUTABLE_FUNCTION_AT not in (symbol.metadata or {})):
                ty = self.tr.whole_of(self.tr.value_ty(bound))
                if ty is not None and ty[0] == "held":  # ``const f = book.seal``: a second name of that function
                    (self.typed_names if bound is not None and bound[0] == "local" and self.tr.has_own_type(bound) else self.names).append(node)
                    return ty[1], "receiver_method"
                if symbol is not None and bound is not None and bound[0] == "local":
                    _, module, name = bound
                    if self.tr.flow(module, name, module.tree.root_node) is not None:
                        return None, ""  # a name whose new value has no known call target
            return node, tier
        if (taken := _taken(fn)) is not None:
            obj, prop = taken
            if (own := self.tr.own_commonjs_read(self.m, fn)) is not None:
                return _run_by_a_call(own), "same_file"
            if obj is not None and obj.type == "super":
                ot = self.infer(obj)
                r = self.tr.method_of(ot[1].side(ot[0]), prop) if ot is not None else None
                return (self.tr.of_that_name(r[1], static=ot[0] == "static"), "receiver_method") if ot is not None and r else (None, "")
            receiver = self.type_of_receiver(obj)
            loaded = self.required_export(obj, receiver, prop) if required is _UNASKED else required
            if loaded is None:
                return self.member(receiver, prop)
            selected = self.node_of(loaded)
            if selected[0] is None:
                return selected
            selected_names, selected_typed_names = self.names, self.typed_names
            self.names, self.typed_names = [], []
            member = self.member(self.tr.whole_of(receiver) or receiver, prop)
            if member[0] is not None and (node := self.tr.graph.get_node(member[0])) is not None:
                if member_body(node) == selected[0]:
                    return member
            self.names, self.typed_names = selected_names, selected_typed_names
            return selected
        ty = self.infer(fn)  # ``open()()``, ``(quick ? a : b)()``
        return (run, "receiver_method") if (run := _run_by_a_call(ty)) is not None else (None, "")

    def target_of(self, fn: Any) -> str | None:
        """The symbol of the project that a callee means, wherever it stands."""
        before = self.names, self.typed_names
        try:
            return self.standing_at(fn, lambda: self._resolved(fn))[0]
        finally:
            self.names, self.typed_names = before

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

    def class_receiver(self, ot: Any) -> Any:
        """The class side of a receiver, including an instance with separately tracked own members."""
        while ot is not None and ot[0] == "obj" and len(ot) > 3:
            ot = ot[3]
        return ot if ot is not None and ot[0] in ("class", "static") else None

    def declared_method(self, ot: Any, prop: str) -> tuple[str | None, str]:
        """The method declared by a class, at the certainty of its ordinary lookup."""
        if (ot := self.class_receiver(ot)) is None:
            return None, ""
        side = ot[0]
        method = self.tr.method_of(ot[1].side(side), prop)
        if method is None:
            return None, ""
        tier = self._tier(ot[1].module) if side == "static" else "receiver_method"
        return self.tr.of_that_name(method[1], static=side == "static"), tier

    def constructor_member(self, ot: Any, writes: list[str], declared: str) -> str | None:
        """A straight-line write on this in the constructor supplies the method to every instance."""
        if (side := self.class_receiver(ot)) is None or side[0] != "class" or self.tr.kind_of(declared)[1] is not None:
            return None
        module = side[1].module
        own = [
            (symbol, write)
            for symbol in writes
            for write in module.installations.get(symbol, ())
            if write.keys[0] != "prototype" or len(write.keys) == 1
        ]
        for symbol, write in own if len(own) == 1 else ():
            if not self.tr.certain_installation(symbol):
                continue
            if write.scope is None or not write.direct:
                continue
            root = module.tree.root_node.descendant_for_byte_range(write.root, write.root + 1)
            if root is not None and root.type == "this":
                method = _function_around(root)
                if method.type != "method_definition" or _text(method.child_by_field_name("name")) != "constructor":
                    continue
                first_return = self.tr.worked_out(
                    ("constructor_return", module.path, method.start_byte),
                    lambda method=method: next(
                        (ret.start_byte for ret in walk_syntax(method, {"return_statement"}) if _function_around(ret) == method),
                        method.end_byte,
                    ),
                )
                if first_return is not None and first_return > write.root:
                    return symbol
        return None

    def _prototype_writes(self, klass: ClassInfo, prop: str) -> list[tuple[int, str, bool]]:
        if klass.node_id is None or not klass.module.installations:
            return []
        module = klass.module
        members = self.tr.member_writes(module)
        return sorted(
            (write.root, symbol, write.direct and self.tr.certain_installation(symbol))
            for symbol in members.get(("class", klass.node_id, prop), ())
            for write in module.installations.get(symbol, ())
            if write.scope is None and write.keys == ["prototype", prop]
        )

    def _is_body_method(self, klass: ClassInfo, prop: str, declared: str) -> bool:
        return self.tr.kind_of(declared)[1] is None and any(node.type == "method_definition" for node in klass.functions.get(prop, ()))

    def prototype_member(self, ot: Any, prop: str, site: Node) -> str | None:
        """The latest unconditional write to a declared method's prototype slot before this call."""
        if prop not in self.tr.prototype_names or (side := self.class_receiver(ot)) is None or side[0] != "class":
            return None
        method = self.tr.method_of(side[1], prop)
        if method is None:
            return None
        owner, declared = method
        if not self._is_body_method(owner, prop, declared):
            return None
        for klass in self.tr._chain(side[1], prop):
            if prop in klass.module.prototype_names:
                sites = self.tr.worked_out(
                    ("prototype_writes", klass.module.path, klass.node_id, prop),
                    lambda klass=klass: self._prototype_writes(klass, prop),
                )
                stop = len(sites) if sites else 0
                if stop and klass.module is self.m and _function_around(site).type == "program":
                    stop = bisect_left(sites, site.start_byte, key=itemgetter(0))
                if stop:
                    _, symbol, direct = sites[stop - 1]
                    return symbol if direct and not self._before_installation(site, symbol) else None
            if klass is owner:
                break
        return None

    def member(self, ot: Any, prop: str) -> tuple[str | None, str]:
        """Graph node and tier of a member of a value of this type."""
        if ot is None or self.imported_member_writes(ot, prop):
            return None, ""
        if ot[0] == "one of":  # one method for all of them, as when a subclass does not replace it
            if (chosen := _preferred_class(ot)) is not None:
                return self.member(chosen, prop)
            found = {self.member(o, prop) for o in self.with_member(ot, prop)}
            return found.pop() if len(found) == 1 else (None, "")
        explicit = self.tr.exported_member_value(ot, prop, consumer=self.m, explicit_only=True)
        if explicit is not None:
            if explicit[0] == "one of":
                return None, ""
            if (called := _run_by_a_call(explicit)) is not None:
                return called, "receiver_method"
        declared = self.declared_method(ot, prop)
        if installed := self.tr.installed(ot, prop):
            if declared[0] is not None:
                constructor = self.constructor_member(ot, installed, declared[0])
                return (constructor, "receiver_method") if constructor is not None else declared
            if len(installed) == 1 and len(_instance_sites(ot)) < 2 and self.tr.certain_installation(installed[0]):
                return installed[0], "receiver_method"
            if ot[0] == "obj" and isinstance(own := ot[2].get(prop), str):
                return own, "receiver_method"
            return None, ""
        if declared[0] is not None and ot[0] != "obj":
            return declared
        if ot[0] == "ns":
            bound = self.tr.namespace_member(self.m, ot, prop)
            if bound is not None and (bound[0] != "cjs" or self.tr.value_ty(bound) not in (None, _UNKNOWN)):
                return self.node_of(bound)
            return self.from_namespace_value(ot[1], prop, lambda whole: self.member(whole, prop)) or (None, "")
        if ot[0] == "obj" and isinstance(ot[2].get(prop), str):
            return ot[2][prop], "receiver_method"
        if ot[0] == "obj":
            if (bound := self.written_commonjs_member(ot, prop)) is not None:
                if (found := self.node_of(bound))[0] is not None:
                    return found
            if len(ot) > 3 and ot[2].get(prop) is None:
                if (found := self.member(ot[3], prop))[0] is not None:
                    return found
        exported = self.tr.exported_member_value(ot, prop, consumer=self.m)
        if exported is not None and (called := _run_by_a_call(exported)) is not None:
            return called, "receiver_method"
        return None, ""

    def _before_installation(self, site: Node, symbol: str) -> bool:
        writes = self.m.installations.get(symbol, ())
        if not writes:
            return False
        home = _function_around(site)
        if any(write.root > site.start_byte and write.scope == (None if home.type == "program" else home.start_byte) for write in writes):
            return True
        if home.type != "function_declaration" or home.parent != self.m.tree.root_node:
            return False
        first = min((write.root for write in writes if write.scope is None), default=None)
        if first is None:
            return False
        name = _text(home.child_by_field_name("name"))
        calls = self.tr.worked_out(("early_calls", self.m.path), self._top_calls) or {}
        return calls.get(name, first) < first

    def _top_calls(self) -> dict[str, int]:
        """Where the file itself first calls each of its functions, in one walk for all names."""
        first: dict[str, int] = {}
        for call in walk_syntax(self.m.tree.root_node, {"call_expression"}):
            callee = self.callee(call)
            if callee is not None and callee.type == "identifier" and _function_around(call).type == "program" and self.tr.scope_of(self.m, callee) is None:
                name = _text(callee)
                first[name] = min(call.start_byte, first.get(name, call.start_byte))
        return first

    def required_member(self, obj: Any, ot: Any, prop: str) -> tuple[str | None, str]:
        """The named export of the module requested at this call site."""
        return self.node_of(self.required_export(obj, ot, prop))

    def required_export(self, obj: Node | None, ot: tuple | None, prop: str) -> tuple | None:
        """The property of the required module, with the same decision for uses and call targets."""
        if self.imported_member_writes(ot, prop):
            return None
        loaded = self.required_module_read(obj)
        if loaded is None:
            return None
        target, runtime_only = loaded
        if target.has_esm:
            return None if runtime_only else self.tr.resolve_export(target, prop, declared_only=True)
        if prop == "default":
            return self.tr.commonjs_default_property(target)
        bound = self.tr.resolve_export(target, prop, runtime_only=runtime_only)
        if bound is not None and bound[0] == "cjs" and self.tr.value_ty(bound) in (None, _UNKNOWN):
            return None
        return bound

    def required_module_read(self, obj: Any) -> tuple[Module, bool] | None:
        """The loaded module behind a require expression or a stable alias of that expression."""
        obj = _unwrap(obj)
        if obj is None:
            return None
        if (direct := self.tr.required_module(self.m, obj)) is not None:
            return direct, True
        if not self.m.required or obj.type != "identifier":
            return None
        name = _text(obj)
        if name in self.m.assigned:
            return None
        if name not in self.m.imports:
            value = _unwrap(self.m.variables.get(name, (None, None))[1])
            if value is None or value.type != "identifier":
                return None
        if self.tr.scope_of(self.m, obj) is not None:
            return None
        seen = set()
        while name not in seen and name not in self.m.assigned:
            seen.add(name)
            if (imported := self.m.imports.get(name)) is not None and name in self.m.required and imported[1] == "*":
                target = self.tr.target(self.m, imported[0], "require")
                return (target, name in self.m.require_imports) if target is not None else None
            bound = self.tr.bind_module_name(self.m, name)
            if bound is None or bound[0] != "local" or bound[1] is not self.m:
                break
            value = _unwrap(self.m.variables.get(bound[2], (None, None))[1])
            if value is None or value.type != "identifier":
                break
            name = _text(value)
        return None

    def required_member_alias(self, callee: Node) -> tuple[str | None, str]:
        """The named export behind a stable local alias such as ``const go = lib.f``."""
        if not self.m.required or callee.type != "identifier":
            return None, ""
        name = _text(callee)
        if name not in self.m.variables:
            return None, ""
        seen: set[str] = set()
        while name not in seen and name not in self.m.assigned:
            value = _unwrap(self.m.variables.get(name, (None, None))[1])
            if value is None:
                break
            member = _taken(value)
            if member is None and value.type != "identifier":
                break
            if not seen and self.tr.scope_of(self.m, callee) is not None:
                break
            if member is not None:
                obj, prop = member
                return self.required_member(obj, self.infer(obj), prop)
            seen.add(name)
            name = _text(value)
        return None, ""

    def call(self, node: Any) -> None:
        self.names, self.typed_names = [], []
        self.receiver = None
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
        ot, prop, called = None, "", fn
        if (taken := _taken(fn)) is not None:
            obj, prop = taken
            if prop in ("call", "apply") and obj is not None:
                called = _unwrap(obj)
                if (member := _taken(called)) is None:
                    target, tier = self._resolved(called)
                    if target is not None and self.kinds.get(target, NodeKind.FUNCTION) != NodeKind.CLASS:
                        self.edge(node, called, target, tier, "call")
                        self.call_mutable_values(node, called, target)
                        return
                else:
                    taken = member
                    obj, prop = taken
            ot = self.infer(obj)
            self.receiver = (extent(obj), ot) if obj is not None else None
            if called == fn:
                self.hand_in(ot, prop, _arguments(node))
        required = self.required_export(taken[0], ot, prop) if taken is not None else None
        legacy, legacy_tier = self.node_of(required) if taken is not None else self.required_member_alias(called)
        legacy_names, legacy_typed_names = self.names, self.typed_names
        target, tier = self._resolved(called, required=required)
        forwarded = called
        if called != fn:
            if target is not None and self.kinds.get(target, NodeKind.FUNCTION) == NodeKind.CLASS:
                target, tier = None, ""
            if legacy is not None and self.kinds.get(legacy, NodeKind.FUNCTION) == NodeKind.CLASS:
                legacy, legacy_tier = None, ""
            if target is None and legacy is None and (taken := _taken(fn)) is not None:
                # The receiver has its own method named call or apply.
                called = fn
                obj, prop = taken
                ot = self.infer(obj)
                self.receiver = (extent(obj), ot) if obj is not None else None
                self.hand_in(ot, prop, _arguments(node))
                self.names, self.typed_names = [], []
                required = self.required_export(obj, ot, prop)
                legacy, legacy_tier = self.node_of(required)
                legacy_names, legacy_typed_names = self.names, self.typed_names
                target, tier = self._resolved(fn, required=required)
        if target is not None and (replacement := self.prototype_member(ot, prop, node)) and target == self.declared_method(ot, prop)[0]:
            target, tier = replacement, "receiver_method"
        early = target if target is not None and self._before_installation(node, target) else None
        installed = target if early is None else None
        installed_tier = tier
        if legacy is not None and legacy != early:
            target, tier = legacy, legacy_tier
            self.names, self.typed_names = legacy_names, legacy_typed_names
        if target is not None and (early is None or target != early):
            hook = fn.type == "identifier" and is_hook_name(_text(fn)) and self.kinds.get(self.owner(self.line_of(node))) in _REACT
            kind = EdgeType.USES_HOOK if hook else EdgeType.CALLS
            self.edge(node, called, target, tier, "call", kind)
            if _preferred_class(ot) is not None:
                alternatives = {self.member(option, prop)[0] for option in _options(ot)}
                self.may_run(node, called, sorted(symbol for symbol in alternatives if symbol is not None and symbol != target))
            if (side := self.class_receiver(ot)) is not None and self.declared_method(side, prop)[0] == target:
                writes = self.tr.installed(side, prop, possible_bases=True)
                if ot is not side:
                    writes = [*writes, *self.tr.installed(ot, prop, possible_bases=True)]
                method = self.tr.method_of(side[1].side(side[0]), prop)
                if side[0] == "class" and method is not None and not self._is_body_method(method[0], prop, method[1]):
                    writes = [
                        write
                        for write in writes
                        if not any(row.keys == ["prototype", prop] for row in side[1].module.installations.get(write, ()))
                    ]
                self.may_run(node, called, (write for write in writes if write != target and not self._before_installation(node, write)))
            if installed is not None:
                self.names, self.typed_names = [], []
                if installed != target:
                    self.edge(node, called, installed, installed_tier, "call", kind)
                symbol = self.tr.graph.get_node(installed)
                metadata = (symbol.metadata or {}) if symbol is not None else {}
                if symbol is not None and (body := member_body(symbol)) is not None and body != target:
                    self.edge(node, called, body, installed_tier, "call", kind)
                if taken is not None and prop in self.tr.fields and MEMBER_INSTALLATIONS in metadata:
                    self.fields.member(called, *taken)
            self.call_mutable_values(node, called, target)
            if called != fn:
                return
            self.tr.given.inside(self, node, target)
            self.give_bases(node, target)
            self.tr.sends.inside(self, node, target)
            if target in self.tr.constants:  # a constant may hold a client of a package: ``const api = ofetch.create()``
                self.tr.requests.call(self, node, _arguments(node))
            return
        self.tr.stats["unresolved"] += 1
        if (taken := _taken(fn)) is not None:  # ``this.onSave()`` runs what the field holds
            self.fields.member(fn, *taken, called=True)
        arguments = _arguments(node)
        self.tr.requests.call(self, node, arguments)
        self.tr.loads.call(self, node, arguments)
        self.tr.given.outside(self, node, arguments)
        if self.tr.value_ty(required) in (_NOTHING, _ABSENT_MEMBER):
            return
        found: list[str | None] = [early] if early is not None else []
        if taken is not None:
            found.extend(self.tr.installed(ot, prop, possible_bases=True))
            if ot and ot[0] == "ns":
                found.extend(ot[1].named_installations.get(prop, ()))
        own = self.tr.own_commonjs_read(self.m, called) if taken is not None else None
        if own is not None:
            options = _options(own)
        elif taken is not None and called == fn and self.imported_member_writes(ot, prop):
            options = _options(self.member_ty(ot, prop))
        else:
            options = (
                [value for option in _options(self.infer(forwarded)) for value in _options(self.tr.whole_of(option))]
                if taken is None or forwarded != fn else []
            )
            if not options and taken is not None and ot is not None:
                if ot[0] == "ns" and (bound := self.tr.namespace_member(self.m, ot, prop)) is not None and bound[0] == "cjs":
                    exported = self.tr.value_ty(bound)
                else:
                    exported = self.tr.exported_member_value(ot, prop, consumer=self.m) if ot[0] == "obj" else None
                if exported is not None and exported[0] == "one of":
                    options = _options(exported)
        if any(option[0] == "held" for option in options):
            found = [option[1] if option[0] == "held" else None for option in options]
        elif ot and ot[0] == "one of":
            found = [self.member(option, prop)[0] for option in ot[1]]
            found += [write for option in ot[1] for write in self.tr.installed(option, prop, possible_bases=True)]
            found += [way for option in ot[1] if option[0] == "class" for way in self.tr.choices(option[1], prop)]
        elif ot and ot[0] == "class":
            found += self.tr.choices(ot[1], prop)
        self.may_run(node, fn, found)

    def call_mutable_values(self, site: Any, named: Any, binding: str) -> None:
        symbol = self.tr.graph.get_node(binding)
        if symbol is None or MUTABLE_FUNCTION_AT not in (symbol.metadata or {}):
            return
        functions, exact = self.mutable_values(named, binding)
        if exact:
            self.names, self.typed_names = [], []
            self.edge(site, named, functions[0], "receiver_method", "call")
        else:
            self.may_run(site, named, functions)

    def give_bases(self, call: Any, target: str) -> None:
        """Notes the classes that a call gives to a function which extends them, ``walks(Animal)``: a class of another file is built on them."""
        m = self.tr.modules.get(target.partition(":")[0])
        for index in self.tr.bases_asked(m).get(target, ()) if m is not None else ():
            args = _arguments(call)
            for option in _options(self.infer(args[index])) if index < len(args) else ():
                if (given := self.tr.whole_of(option)) is not None and given[0] == "static" and given[1].node_id is not None:
                    prefix = self.tr.note_prefix
                    self.tr.bases_given[self.m.path].add((prefix + target, index, prefix + given[1].node_id))

    def may_run(self, site: Any, named: Any, found: Iterable[str | None]) -> None:
        """Notes what a call may run: one of several, or something that is not known. *named*: what is called, as it is written."""
        targets = [target for target in dict.fromkeys(found) if target is not None]
        if targets:
            place = self.place(site, named)
            caller = self.owner(place["call_line"])
            for target in targets:
                if caller == target and self.shadows_self_call(named, target):
                    continue
                self.possible.append((place, caller, target))
                for built in self.building:
                    self.tr.built[self.m.path, built].append((target, MAY_RUN, place))

    def new(self, node: Any) -> None:
        self.names, self.typed_names = [], []
        made = _unwrap(node.child_by_field_name("constructor"))
        c = self.class_value(made)
        if c is not None and c.node_id is not None:
            self.edge(node, made, c.node_id, self._tier(c.module), "new")
            choices = self.tr.whole_of(self.infer(made)) if c.module is not self.m else None
            if choices is not None and _preferred_class(choices) is not None:
                self.may_run(node, made, (option[1].node_id for option in choices[1] if option[0] == "static" and option[1] is not c))
            self.fields.made(node, c, _arguments(node))
        elif c is None and (own := self.own_class(made)) is not None:
            self.edge(node, made, own.node_id, "receiver_method", "new")
        elif c is None:
            self.tr.requests.new(self, node, _arguments(node))
            self.tr.given.outside(self, node, _arguments(node))
            target, tier = self._resolved(made) if made is not None else (None, "")
            component = self.tr.graph.get_node(target) if target is not None else None
            if component is not None and component.kind == NodeKind.COMPONENT:
                self.edge(node, made, target, tier, "new")  # ``new App({ target })``, as a Svelte app is started

    def own_class(self, made: Any) -> ClassInfo | None:
        """The class that ``new this(..)`` in a static member and ``new x.constructor(..)`` build: that of the object, which can
        be one that extends it."""
        if made is None:
            return None
        if made.type == "this":
            of, side = made, "static"  # the class itself, and not an object of it
        elif made.type == "member_expression" and _text(made.child_by_field_name("property")) == "constructor":
            of, side = made.child_by_field_name("object"), "class"
        else:
            return None
        ty = self.infer(of)
        return ty[1] if ty is not None and ty[0] == side else None

    def link_possible(self) -> None:
        """One uncertain link to each method a call may run."""
        for place, caller, target in self.possible:
            self.tr.called[caller, target] += places_of(place)
            metadata = {"resolution_tier": "receiver_method", **place, "call_kind": "possible", "language": "typescript"}
            self.edges.append(Edge(source_id=caller, target_id=target, type=EdgeType.CALLS, confidence=MAY_RUN, metadata=metadata))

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


def trace_ts_calls(
    graph: KnowledgeGraph, frontend_root: Path, changed_files: set[str] | None = None, *, constructors: Mapping[str, str | None] | None = None
) -> dict:
    """Add CALLS / RENDERS / USES_HOOK edges for call sites inside TS/JS files (all files, or only ``changed_files``). It says how many, and as
    ``asked_again`` of which other files the requests are new ones."""
    if not frontend_root or not Path(frontend_root).exists():
        return {}
    from pipeline.languages.ts_public_api import mark_public_api  # it reads this module's tables

    tracer = TsCallTracer(graph, Path(frontend_root))
    frames = sys.getrecursionlimit()
    sys.setrecursionlimit(max(frames, _MAX_FRAMES))
    try:
        added = tracer.run(changed_files, constructors=constructors)
        mark_public_api(tracer)
    finally:
        sys.setrecursionlimit(frames)
        tracer.let_go()
        if (files := typescript_files()) is not None:
            files.clear()
        TsCallTracer.is_shadowed.cache_clear()  # they hold the trees, too
        for kept in (_parameters, _type_parameter, _type_parameters_in, _types_declared_in, names_from_react):
            kept.cache_clear()
        from pipeline import ts_import_resolver as tsr

        tsr.LOADED.clear()
    logger.info("TS call tracer: %d edges (%s)", added, dict(tracer.stats.most_common(12)))
    return {"edges": added, **tracer.stats, "asked_again": tracer.asked_again}
