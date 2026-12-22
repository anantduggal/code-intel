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
and a method found from a receiver's declared type is receiver_method (0.8). There is no name-only fallback, and
calls through interface members are not linked.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tree_sitter import Parser

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from pipeline.ts_recover import parse_ts

logger = logging.getLogger(__name__)

_FUNCTIONS = frozenset({
    "function_declaration", "generator_function_declaration", "function_expression", "generator_function",
    "arrow_function", "method_definition",
})
_CLASSES = frozenset({"class_declaration", "abstract_class_declaration", "class"})
_SPAN_KINDS = frozenset({
    NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.COMPONENT, NodeKind.HOOK, NodeKind.CLASS, NodeKind.CONSTANT,
})
_CALLABLE = frozenset({NodeKind.FUNCTION, NodeKind.COMPONENT, NodeKind.HOOK, NodeKind.CONSTANT, NodeKind.CLASS})
# Name lookups prefer a value over a type of the same name (`const X` and `type X` may coexist).
_DECL_RANK = {
    NodeKind.FUNCTION: 0, NodeKind.COMPONENT: 0, NodeKind.HOOK: 0, NodeKind.CLASS: 1, NodeKind.CONSTANT: 2,
    NodeKind.ENUM: 3, NodeKind.INTERFACE: 4, NodeKind.TYPE_ALIAS: 5,
}
_ELEM_GENERICS = frozenset({"Array", "ReadonlyArray", "Set", "ReadonlySet", "Iterable", "IterableIterator", "AsyncIterable"})
_MAP_GENERICS = frozenset({"Map", "ReadonlyMap", "WeakMap", "Record"})
_PROMISES = frozenset({"Promise", "PromiseLike"})
_ELEM_CALLBACKS = frozenset({
    "map", "forEach", "filter", "find", "findLast", "findIndex", "findLastIndex", "some", "every", "flatMap", "sort",
    "toSorted",
})
_ELEM_RESULTS = frozenset({"find", "findLast", "at", "pop", "shift"})
_SAME_RESULTS = frozenset({"filter", "slice", "concat", "reverse", "sort", "toSorted", "toReversed"})
_UNKNOWN = ("unknown",)
# Subtrees no runtime call can sit in: type syntax and imports. The walk skips them (and leaves) because its cost is
# per visited node: on TanStack query (510 files) this cut the walk's visits from 142k, with identical edges.
_NO_CALLS = frozenset({
    "type_annotation", "type_arguments", "type_parameters", "interface_declaration", "type_alias_declaration",
    "import_statement", "ambient_declaration", "implements_clause", "extends_type_clause", "type_predicate_annotation",
    "asserts_annotation", "comment", "predefined_type", "type_identifier", "nested_type_identifier", "generic_type",
    "object_type", "union_type", "intersection_type", "function_type", "constructor_type", "array_type",
    "tuple_type", "readonly_type", "lookup_type", "index_type_query", "conditional_type", "literal_type",
    "parenthesized_type", "type_query", "infer_type", "template_literal_type",
})
_MAX_DEPTH = 400
_MAX_CHAIN = 12


def _text(node: Any) -> str:
    return node.text.decode("utf-8", errors="replace") if node is not None else ""


@dataclass
class ClassInfo:
    module: Module
    name: str
    node_id: str | None
    methods: dict[str, str] = field(default_factory=dict)
    fields: dict[str, tuple[str, Any]] = field(default_factory=dict)  # name -> ("ann", type node) | ("expr", expr)
    returns: dict[str, Any] = field(default_factory=dict)  # method name -> return type annotation
    heritage: Any = None  # the `extends` value expression
    shape: bool = False  # an interface / object type: fields only


@dataclass
class Module:
    path: str
    tree: Any
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)  # local -> (specifier, name | default | *)
    exports: dict[str, tuple] = field(default_factory=dict)  # name -> (local, n) | (from, spec, n) | (ns, spec)
    stars: list[str] = field(default_factory=list)
    has_esm: bool = False
    decls: dict[str, str] = field(default_factory=dict)  # top-level name -> graph node id
    classes: dict[str, ClassInfo] = field(default_factory=dict)
    variables: dict[str, tuple[Any, Any]] = field(default_factory=dict)  # top-level name -> (annotation, value)
    returns: dict[str, Any] = field(default_factory=dict)  # top-level function name -> return annotation


class TsCallTracer:
    """Resolves the call sites of TS/JS files of one frontend root (graph paths under ``frontend/``)."""

    def __init__(self, graph: KnowledgeGraph, frontend_root: Path) -> None:
        from pipeline import ts_import_resolver as tsr
        from pipeline.ts_parser import _TS_GRAMMAR_EXTENSIONS, TS_LANGUAGE, TSX_LANGUAGE

        self.graph = graph
        self.root = frontend_root
        self._tsr = tsr
        self._ts_ext = _TS_GRAMMAR_EXTENSIONS
        self._parsers = {"ts": Parser(TS_LANGUAGE), "tsx": Parser(TSX_LANGUAGE)}
        # The import resolver ran moments ago on the same root and left its package index and tsconfigs here, so
        # the tracer does not read and JSONC-parse ~200 files a second time. Recomputed when absent.
        loaded = tsr.LOADED.pop(Path(frontend_root).resolve(), None)
        if loaded is not None:
            self.workspace, self.tsconfigs = loaded
        else:
            self.workspace = tsr._build_workspace_index(frontend_root)
            self.tsconfigs = tsr._load_tsconfigs(frontend_root, self.workspace)
        self.suffix_index = tsr._build_suffix_index(graph)
        self.modules: dict[str, Module | None] = {}
        self._targets: dict[tuple[str, str], Module | None] = {}
        self._field_cache: dict[tuple[int, str], Any] = {}
        self._var_cache: dict[tuple[str, str], Any] = {}
        self._busy: set = set()
        self.nodes_by_file: dict[str, list] = defaultdict(list)
        for n in graph.iter_nodes():
            if n.file_path.startswith("frontend/"):
                self.nodes_by_file[n.file_path].append(n)
        self.pairs: set[tuple[str, str]] = set()
        for e in graph.iter_edges():
            if e.type in (EdgeType.CALLS, EdgeType.RENDERS, EdgeType.USES_HOOK) and e.source_id.startswith("frontend/"):
                self.pairs.add((e.source_id, e.target_id))
        self.stats: Counter = Counter()
        # (caller, local name) -> what a JSX tag / hook call of that name resolved to (None: not a repo symbol)
        self.site_names: dict[tuple[str, str], str | None] = {}
        self.dropped: list[tuple[Edge, Any]] = []

    # -- modules ---------------------------------------------------------------------------------------------------

    def module(self, path: str) -> Module | None:
        if path in self.modules:
            return self.modules[path]
        self.modules[path] = None
        from pipeline.ts_parser import PARSED

        cached = PARSED.pop(path, None)
        if cached is not None:
            # Parsed earlier in this build: the very tree the graph's definitions came from. Re-reading the file to
            # compare cost one open per file (0.1 s on 510 files) and could only disagree if it changed mid-build.
            tree = cached[1]
        else:
            try:
                source = (self.root / path.removeprefix("frontend/")).read_bytes()
            except OSError:
                return None
            tree = parse_ts(self._parsers["ts" if Path(path).suffix in self._ts_ext else "tsx"], source)
        m = Module(path=path, tree=tree)
        self._index(m)
        self.modules[path] = m
        return m

    def _index(self, m: Module) -> None:
        ranked: dict[str, tuple[int, str]] = {}
        methods: dict[str, dict[str, str]] = defaultdict(dict)
        for n in self.nodes_by_file.get(m.path, ()):
            if n.kind == NodeKind.METHOD:
                qual = n.id[len(m.path) + 1:].rsplit(":", 1)[0]
                cls, _, meth = qual.partition(".")
                methods[cls].setdefault(meth, n.id)
            elif n.kind in _DECL_RANK:
                r = _DECL_RANK[n.kind]
                if n.name not in ranked or r < ranked[n.name][0]:
                    ranked[n.name] = (r, n.id)
        m.decls = {k: v for k, (_r, v) in ranked.items()}

        for child in m.tree.root_node.children:
            if child.type == "ERROR":
                continue
            if child.type == "import_statement":
                self._index_import(m, child)
            elif child.type == "export_statement":
                self._index_export(m, child, methods)
            else:
                self._index_declaration(m, child, methods)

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
            if value is not None and value.type == "call_expression":  # export default memo(Comp)
                args = value.child_by_field_name("arguments")
                first = next((a for a in args.named_children), None) if args is not None else None
                value = _unwrap(first)
            if value is not None and value.type == "identifier":
                m.exports["default"] = ("local", _text(value))

    def _index_declaration(self, m: Module, decl: Any, methods: dict) -> list[str]:
        """Record a top-level declaration; returns the names it binds."""
        t = decl.type
        if t in ("function_declaration", "generator_function_declaration"):
            name = _text(decl.child_by_field_name("name"))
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
                    if fn is not None and fn.type in _FUNCTIONS and fn.child_by_field_name("return_type") is not None:
                        m.returns[n] = fn.child_by_field_name("return_type")
                    if _is_require(value):
                        m.imports[n] = (_require_spec(value), "*")
                elif name.type == "object_pattern" and _is_require(value):
                    spec = _require_spec(value)
                    for p in name.named_children:
                        if p.type == "shorthand_property_identifier_pattern":
                            m.imports[_text(p)] = (spec, _text(p))
                        elif p.type == "pair_pattern":
                            key, val = p.child_by_field_name("key"), p.child_by_field_name("value")
                            if key is not None and val is not None and val.type == "identifier":
                                m.imports[_text(val)] = (spec, _text(key))
            return names
        if t in ("interface_declaration", "type_alias_declaration"):
            info = self.shape_info(m, decl)
            if info is not None:
                m.classes.setdefault(info.name, info)
            return [_text(decl.child_by_field_name("name"))]
        if t == "enum_declaration":
            return [_text(decl.child_by_field_name("name"))]
        return []

    def shape_info(self, m: Module, decl: Any) -> ClassInfo | None:
        """An interface or object type alias as a fields-only type: its property types, no methods (calls through
        an interface member are not linked)."""
        name = _text(decl.child_by_field_name("name"))
        body = decl.child_by_field_name("body") if decl.type == "interface_declaration" else decl.child_by_field_name("value")
        if not name or body is None or body.type not in ("object_type", "interface_body"):
            return None
        info = ClassInfo(module=m, name=name, node_id=None, shape=True)
        for p in body.named_children:
            if p.type == "property_signature":
                pname, ann = p.child_by_field_name("name"), p.child_by_field_name("type")
                if pname is not None and ann is not None:
                    info.fields[_text(pname)] = ("ann", ann)
            elif p.type == "method_signature":
                info.fields.setdefault(_text(p.child_by_field_name("name")), ("method", None))
        for h in decl.named_children:
            if h.type == "extends_type_clause":
                info.heritage = next(iter(h.named_children), None)
        return info

    def class_info(self, m: Module, decl: Any, methods: dict | None = None) -> ClassInfo | None:
        name_node = decl.child_by_field_name("name")
        if name_node is None:
            return None
        name = _text(name_node)
        if methods is None:
            methods = {}
        info = ClassInfo(module=m, name=name, node_id=m.decls.get(name) if decl.parent == m.tree.root_node or (
            decl.parent is not None and decl.parent.type == "export_statement") else None,
            methods=dict(methods.get(name, {})))
        for h in decl.named_children:
            if h.type == "class_heritage":
                for clause in h.named_children:
                    if clause.type == "extends_clause":
                        info.heritage = clause.child_by_field_name("value") or next(iter(clause.named_children), None)
        body = decl.child_by_field_name("body")
        for member in body.named_children if body is not None else ():
            if member.type in ("public_field_definition", "property_definition", "field_definition"):
                fname = member.child_by_field_name("name") or member.child_by_field_name("property")
                if fname is None:
                    continue
                ann, value = member.child_by_field_name("type"), member.child_by_field_name("value")
                if ann is not None:
                    info.fields[_text(fname)] = ("ann", ann)
                elif value is not None:
                    info.fields[_text(fname)] = ("expr", value)
            elif member.type in ("method_definition", "abstract_method_signature", "method_signature"):
                mname = _text(member.child_by_field_name("name"))
                ret = member.child_by_field_name("return_type")
                if any(c.type == "get" for c in member.children) and ret is not None:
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

    def target(self, m: Module, spec: str) -> Module | None:
        key = (m.path, spec)
        if key in self._targets:
            return self._targets[key]
        self._targets[key] = None
        tsr = self._tsr
        if tsr._is_third_party(spec, self.workspace):
            return None
        tsconfig = tsr._find_tsconfig_for_file(m.path, self.tsconfigs)
        path, _conf, _method = tsr._resolve_import_specifier(
            spec, m.path, tsconfig, self.workspace, self.suffix_index, self.graph, self.root,
        )
        result = self.module(path) if path else None
        self._targets[key] = result
        return result

    def resolve_export(self, m: Module, name: str, seen: frozenset = frozenset()) -> tuple | None:
        """What ``name`` exported by module ``m`` is: ("local", module, local name) or ("ns", module)."""
        key = (m.path, name)
        if key in seen or len(seen) > _MAX_CHAIN * 4:
            return None
        seen = seen | {key}
        e = m.exports.get(name)
        if e is not None:
            if e[0] == "local":
                return self.bind_module_name(m, e[1], seen)
            t = self.target(m, e[1])
            if t is None:
                return None
            return ("ns", t) if e[0] == "ns" else self.resolve_export(t, e[2], seen)
        if name == "default":
            return None
        found = None
        for spec in m.stars:
            t = self.target(m, spec)
            r = self.resolve_export(t, name, seen) if t is not None else None
            if r is not None:
                if found is not None and _ident(found) != _ident(r):
                    return None  # ambiguous: two stars export different bindings
                found = r
        if found is None and not m.has_esm and name in m.decls:
            return ("local", m, name)  # CommonJS module
        return found

    def bind_module_name(self, m: Module, name: str, seen: frozenset = frozenset()) -> tuple | None:
        """A module-level name of ``m``: its own declaration, or what it imports under that name."""
        if name in m.decls or name in m.classes or name in m.variables:
            if name not in m.imports:
                return ("local", m, name)
        imp = m.imports.get(name)
        if imp is None:
            return ("local", m, name) if name in m.decls else None
        t = self.target(m, imp[0])
        if t is None:
            return None
        return ("ns", t) if imp[1] == "*" else self.resolve_export(t, imp[1], seen)

    # -- types -----------------------------------------------------------------------------------------------------

    def class_named(self, m: Module, ref: Any) -> ClassInfo | None:
        """The class a type or value reference names in module ``m`` (identifier, ``ns.C``)."""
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
        if b is None or b[0] != "local":
            return None
        return b[1].classes.get(b[2])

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
            c = self.class_named(m, n)
            return ("class", c) if c is not None else None
        if t == "generic_type":
            base = n.child_by_field_name("name")
            args_node = n.child_by_field_name("type_arguments")
            args = list(args_node.named_children) if args_node is not None else []
            bname = _text(base).split(".")[-1]
            if bname in _ELEM_GENERICS and args:
                inner = self.ty_from_annotation(m, args[0], depth + 1)
                return ("elem", inner) if inner else None
            if bname in _MAP_GENERICS and args:
                inner = self.ty_from_annotation(m, args[-1], depth + 1)
                return ("map", inner) if inner else None
            if bname in _PROMISES and args:
                inner = self.ty_from_annotation(m, args[0], depth + 1)
                return ("promise", inner) if inner else None
            c = self.class_named(m, base)
            return ("class", c) if c is not None else None
        if t == "array_type":
            inner = self.ty_from_annotation(m, next(iter(n.named_children), None), depth + 1)
            return ("elem", inner) if inner else None
        if t in ("readonly_type", "parenthesized_type"):
            return self.ty_from_annotation(m, next(iter(n.named_children), None), depth + 1)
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

    def base_of(self, c: ClassInfo) -> ClassInfo | None:
        return self.class_named(c.module, c.heritage) if c.heritage is not None else None

    def _chain(self, c: ClassInfo):
        seen = set()
        while c is not None and id(c) not in seen and len(seen) < _MAX_CHAIN:
            seen.add(id(c))
            yield c
            c = self.base_of(c)

    def method_of(self, c: ClassInfo, name: str) -> tuple[ClassInfo, str] | None:
        for k in self._chain(c):
            if name in k.methods:
                return k, k.methods[name]
            if name in k.fields:  # a field (re)declared here shadows the inherited method
                return None
        return None

    def method_return(self, c: ClassInfo, name: str) -> Any:
        for k in self._chain(c):
            if name in k.returns:
                return self.ty_from_annotation(k.module, k.returns[name])
            if name in k.methods:
                return None
        return None

    def field_ty(self, c: ClassInfo, name: str) -> Any:
        for k in self._chain(c):
            if name in k.fields:
                key = (id(k), name)
                if key not in self._field_cache:
                    if key in self._busy:
                        return None
                    self._busy.add(key)
                    how, node = k.fields[name]
                    self._field_cache[key] = (
                        self.ty_from_annotation(k.module, node) if how == "ann"
                        else _Walker(self, k.module, cls=k).infer(node) if how == "expr" else None
                    )
                    self._busy.discard(key)
                return self._field_cache[key]
        return None

    def variable_ty(self, m: Module, name: str) -> Any:
        key = (m.path, name)
        if key not in self._var_cache:
            if key in self._busy:
                return None
            self._busy.add(key)
            ann, value = m.variables.get(name, (None, None))
            ty = self.ty_from_annotation(m, ann) if ann is not None else None
            if ty is None and value is not None:
                ty = _Walker(self, m).infer(value)
            self._var_cache[key] = ty
            self._busy.discard(key)
        return self._var_cache[key]

    def value_ty(self, b: tuple | None) -> Any:
        """The type of a module-level binding used as a value."""
        if b is None:
            return None
        if b[0] == "ns":
            return b
        _, m, name = b
        if name in m.variables:
            return self.variable_ty(m, name)
        if name in m.classes and not m.classes[name].shape:
            return ("static", m.classes[name])
        return None

    def return_ty(self, b: tuple | None) -> Any:
        if b is None or b[0] != "local":
            return None
        _, m, name = b
        if name in m.returns:
            return self.ty_from_annotation(m, m.returns[name])
        return self.factory_ty(m, name)

    def factory_ty(self, m: Module, name: str) -> Any:
        """A function without a return annotation that returns an object literal (``return { batch, schedule }``)
        is a factory: ``x = f(); x.batch()`` reaches code inside ``f``, so the call links to ``f``."""
        key = (m.path, "factory:" + name)
        if key in self._var_cache:
            return self._var_cache[key]
        self._var_cache[key] = None
        nid = m.decls.get(name)
        decl = self._decl_node(m, name)
        body = decl.child_by_field_name("body") if decl is not None else None
        members: set[str] = set()
        stack = [body] if body is not None else []
        while stack:
            n = stack.pop()
            for c in n.named_children:
                if c.type == "return_statement":
                    obj = _unwrap(next(iter(c.named_children), None))
                    if obj is not None and obj.type == "object":
                        for p in obj.named_children:
                            k = p.child_by_field_name("key") or p.child_by_field_name("name")
                            if p.type == "shorthand_property_identifier":
                                members.add(_text(p))
                            elif k is not None:
                                members.add(_text(k))
                elif c.type not in _FUNCTIONS and c.type not in _CLASSES:
                    stack.append(c)
        if nid and members:
            self._var_cache[key] = ("obj", nid, frozenset(members), m)
        return self._var_cache[key]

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

    def run(self, files: set[str] | None = None) -> int:
        added = 0
        for path in sorted(self.nodes_by_file):
            if files is not None and path not in files:
                continue
            if not any(n.kind == NodeKind.FILE for n in self.nodes_by_file[path]):
                continue
            m = self.module(path)
            if m is None:
                continue
            w = _Walker(self, m)
            w.run()
            for e in w.edges:
                self.graph.add_edge(e)
            added += len(w.edges)
        self._drop_name_placeholders(files)
        return added

    def _drop_name_placeholders(self, files: set[str] | None) -> None:
        """The parser links JSX tags and hook calls by bare name (``__unresolved__:Name``, then the first node
        of that name anywhere). Where the import-aware resolution of the same name from the same caller differs or
        finds no repo symbol (a third-party component), or the name never resolved, the placeholder edge goes."""
        def keep(e: Edge) -> bool:
            if e.type not in (EdgeType.RENDERS, EdgeType.USES_HOOK, EdgeType.CALLS):
                return True
            name = (e.metadata or {}).get("placeholder_name")
            if name is None:
                return True
            src_file = e.source_id.split(":", 1)[0]
            if files is not None and src_file not in files:
                return True
            key = (e.source_id, name)
            if key in self.site_names:
                ok = self.site_names[key] == e.target_id
            else:
                ok = not e.target_id.startswith("__unresolved__:")
            if not ok:
                self.stats["placeholder_dropped"] += 1
                self.dropped.append((e, self.site_names.get(key, "unseen")))
            return ok

        self.graph._edges = [e for e in self.graph._edges if keep(e)]


def _ident(b: tuple) -> tuple:
    return ("ns", b[1].path) if b[0] == "ns" else ("local", b[1].path, b[2])


def _unwrap(node: Any) -> Any:
    from pipeline.ts_parser import unwrap_expression

    return unwrap_expression(node)


def _is_require(value: Any) -> bool:
    return (
        value is not None and value.type == "call_expression"
        and _text(value.child_by_field_name("function")) == "require"
    )


def _require_spec(value: Any) -> str:
    args = value.child_by_field_name("arguments")
    s = next((a for a in args.named_children if a.type == "string"), None) if args is not None else None
    return _text(s).strip("'\"`")


def _pattern_names(p: Any, out: set[str]) -> None:
    if p is None:
        return
    t = p.type
    if t in ("identifier", "shorthand_property_identifier_pattern"):
        out.add(_text(p))
    elif t == "pair_pattern":
        _pattern_names(p.child_by_field_name("value"), out)
    elif t in ("assignment_pattern", "object_assignment_pattern"):
        _pattern_names(p.child_by_field_name("left") or next(iter(p.named_children), None), out)
    elif t in ("object_pattern", "array_pattern", "rest_pattern"):
        for c in p.named_children:
            _pattern_names(c, out)


def _declared_names(body: Any) -> set[str]:
    """Names a function body declares (var/let/const, nested functions and classes, catch params), not descending
    into nested functions."""
    out: set[str] = set()
    stack = [body] if body is not None else []
    while stack:
        n = stack.pop()
        for c in n.named_children:
            t = c.type
            if not c.named_child_count or t in _NO_CALLS:
                continue  # declarations are never leaves and never sit in type syntax (same filter as the walk)
            if t in ("function_declaration", "generator_function_declaration", "class_declaration", "abstract_class_declaration"):
                name = c.child_by_field_name("name")
                if name is not None:
                    out.add(_text(name))
                continue
            if t in _FUNCTIONS or t in _CLASSES:
                continue
            if t == "variable_declarator":
                _pattern_names(c.child_by_field_name("name"), out)
            elif t == "catch_clause":
                _pattern_names(c.child_by_field_name("parameter"), out)
            stack.append(c)
    return out


class _Walker:
    """One file: walks every statement, keeps scopes and the class stack, and emits edges."""

    def __init__(self, tracer: TsCallTracer, m: Module, cls: ClassInfo | None = None) -> None:
        self.tr = tracer
        self.m = m
        self.scopes: list[dict[str, Any]] = []
        self.classes: list[ClassInfo | None] = [cls] if cls is not None else []
        self.pending: dict[tuple[int, int], list[Any]] = {}
        self.edges: list[Edge] = []
        spans = []
        for n in tracer.nodes_by_file.get(m.path, ()):
            if n.kind in _SPAN_KINDS and n.start_line:
                spans.append((n.start_line, n.end_line or n.start_line, n.id))
        self.spans = spans
        self.file_id = f"{m.path}:{Path(m.path).name}:File"
        self.kinds = {n.id: n.kind for n in tracer.nodes_by_file.get(m.path, ())}
        self._owner_cache: dict[tuple[int, bool], str] = {}

    # -- owners and edges ------------------------------------------------------------------------------------------

    def owner(self, line: int) -> str:
        """Innermost symbol around ``line``. Top-level initialiser code (``export const x = new C()``, outside any
        function) belongs to the module: it runs at import time, so the File node is its caller."""
        key = (line, bool(self.scopes))
        if key not in self._owner_cache:
            best = None
            for s, e, nid in self.spans:
                if s <= line <= e and (best is None or (e - s) < (best[1] - best[0])):
                    best = (s, e, nid)
            nid = best[2] if best else self.file_id
            if not self.scopes and self.kinds.get(nid) == NodeKind.CONSTANT:
                nid = self.file_id
            self._owner_cache[key] = nid
        return self._owner_cache[key]

    def edge(self, site: Any, target: str | None, tier: str, kind: str, etype: EdgeType = EdgeType.CALLS) -> None:
        if target is None:
            return
        line = site.start_point[0] + 1
        caller = self.owner(line)
        if caller == target or (caller, target) in self.tr.pairs:
            return
        self.tr.pairs.add((caller, target))
        conf = 0.8 if tier == "receiver_method" else 1.0
        self.edges.append(Edge(
            source_id=caller, target_id=target, type=etype, confidence=conf,
            metadata={"resolution_tier": tier, "call_line": line, "call_kind": kind, "language": "typescript"},
        ))
        self.tr.stats[f"{kind}:{tier}"] += 1

    def _tier(self, mod: Module) -> str:
        return "same_file" if mod is self.m else "import_resolved"

    def node_of(self, b: tuple | None) -> tuple[str | None, str]:
        """(graph node id, tier) of a module-level binding."""
        if b is None or b[0] != "local":
            return None, ""
        _, mod, name = b
        nid = mod.decls.get(name)
        return nid, self._tier(mod)

    # -- traversal -------------------------------------------------------------------------------------------------

    def run(self) -> None:
        for child in self.m.tree.root_node.children:
            if child.type != "ERROR":
                self.walk(child, 0)

    def lookup(self, name: str) -> Any:
        for scope in reversed(self.scopes):
            if name in scope:
                return scope[name]
        return None

    def walk(self, node: Any, depth: int) -> None:
        if depth > _MAX_DEPTH or node.type == "ERROR":
            return
        t = node.type
        if t in _CLASSES:
            info = None
            if not self.scopes:
                info = self.m.classes.get(_text(node.child_by_field_name("name")))
            if info is None:
                info = self.tr.class_info(self.m, node)
            self.classes.append(info)
            for c in node.named_children:
                if c.named_child_count and c.type not in _NO_CALLS:
                    self.walk(c, depth + 1)
            self.classes.pop()
            return
        if t in _FUNCTIONS:
            self.function(node, depth)
            return
        if t == "variable_declarator":
            value = node.child_by_field_name("value")
            if value is not None:
                self.walk(value, depth + 1)
            name = node.child_by_field_name("name")
            if self.scopes and name is not None and name.type in ("identifier", "object_pattern"):
                ann = node.child_by_field_name("type")
                ty = self.tr.ty_from_annotation(self.m, ann) if ann is not None else None
                if ty is None and value is not None:
                    ty = self.infer(value)
                if name.type == "identifier":
                    self.scopes[-1][_text(name)] = ty or _UNKNOWN
                elif ty:
                    self.scopes[-1].update(self.destructured(name, ty))
            return
        if t == "for_in_statement":
            right = node.child_by_field_name("right")
            if right is not None:
                self.walk(right, depth + 1)
            left = node.child_by_field_name("left")
            if self.scopes and left is not None and any(c.type == "of" for c in node.children):
                ty = self.infer(right) if right is not None else None
                elem = ty[1] if ty and ty[0] in ("elem", "map") else None
                names: set[str] = set()
                _pattern_names(left, names)
                for n in names:
                    self.scopes[-1][n] = elem if (elem and left.type == "identifier") else _UNKNOWN
            body = node.child_by_field_name("body")
            if body is not None:
                self.walk(body, depth + 1)
            return
        if t == "call_expression":
            self.call(node)
        elif t == "new_expression":
            self.new(node)
        elif t in ("jsx_opening_element", "jsx_self_closing_element"):
            self.jsx(node)
        for c in node.named_children:
            # A leaf (no named children) holds no call, and walk() acts on no leaf type.
            if c.named_child_count and c.type not in _NO_CALLS:
                self.walk(c, depth + 1)

    def function(self, node: Any, depth: int) -> None:
        scope: dict[str, Any] = {}
        hinted = self.pending.pop((node.start_byte, node.end_byte), [])
        params = node.child_by_field_name("parameters")
        single = node.child_by_field_name("parameter")
        plist = list(params.named_children) if params is not None else ([single] if single is not None else [])
        for i, p in enumerate(plist):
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
            for n in names:
                scope[n] = ty if (ty and simple) else _UNKNOWN
            if ty and not simple and p.type in ("required_parameter", "optional_parameter"):
                scope.update(self.destructured(p.child_by_field_name("pattern"), ty))
        body = node.child_by_field_name("body")
        for n in _declared_names(body) if body is not None and body.type == "statement_block" else ():
            scope.setdefault(n, _UNKNOWN)
        self.scopes.append(scope)
        try:
            for p in plist:  # default values may call
                for c in p.named_children:
                    if c.type not in ("identifier", "type_annotation") and not c.type.endswith("pattern"):
                        self.walk(c, depth + 1)
            if body is not None:
                self.walk(body, depth + 1)
        finally:
            self.scopes.pop()

    def destructured(self, pattern: Any, ty: Any) -> dict[str, Any]:
        """``{ a, b: c }`` of a value of type ``ty``: each name's field type (when known)."""
        out: dict[str, Any] = {}
        if pattern is None or pattern.type != "object_pattern" or ty[0] != "class":
            return out
        for p in pattern.named_children:
            if p.type == "shorthand_property_identifier_pattern":
                fty = self.tr.field_ty(ty[1], _text(p))
                if fty:
                    out[_text(p)] = fty
            elif p.type == "pair_pattern":
                key, val = p.child_by_field_name("key"), p.child_by_field_name("value")
                if key is not None and val is not None and val.type == "identifier":
                    fty = self.tr.field_ty(ty[1], _text(key))
                    if fty:
                        out[_text(val)] = fty
        return out

    # -- inference -------------------------------------------------------------------------------------------------

    def cls(self) -> ClassInfo | None:
        return self.classes[-1] if self.classes else None

    def infer(self, expr: Any, depth: int = 0) -> Any:
        if expr is None or depth > 12:
            return None
        t = expr.type
        if t in ("as_expression", "satisfies_expression"):
            parts = list(expr.named_children)
            ty = self.tr.ty_from_annotation(self.m, parts[-1]) if len(parts) > 1 else None
            return ty or self.infer(parts[0] if parts else None, depth + 1)
        if t == "type_assertion":
            parts = list(expr.named_children)
            ty = self.tr.ty_from_annotation(self.m, parts[0].named_children[0]) if parts and parts[0].named_children else None
            return ty or self.infer(parts[-1] if parts else None, depth + 1)
        if t in ("non_null_expression", "parenthesized_expression"):
            return self.infer(next(iter(expr.named_children), None), depth + 1)
        if t == "await_expression":
            ty = self.infer(next(iter(expr.named_children), None), depth + 1)
            return ty[1] if ty and ty[0] == "promise" else ty
        if t == "this":
            c = self.cls()
            return ("class", c) if c is not None else None
        if t == "identifier":
            local = self.lookup(_text(expr))
            if local is not None:
                return None if local is _UNKNOWN else local
            return self.tr.value_ty(self.tr.bind_module_name(self.m, _text(expr)))
        if t == "new_expression":
            ctor = expr.child_by_field_name("constructor")
            name = _text(ctor)
            if name in ("Map", "WeakMap", "Set", "Array"):
                targs = expr.child_by_field_name("type_arguments")
                args = list(targs.named_children) if targs is not None else []
                if args:
                    inner = self.tr.ty_from_annotation(self.m, args[-1])
                    return (("map" if name.endswith("Map") else "elem"), inner) if inner else None
                return None
            c = self.class_value(ctor)
            return ("class", c) if c is not None else None
        if t == "member_expression":
            obj, prop = expr.child_by_field_name("object"), _text(expr.child_by_field_name("property"))
            ot = self.infer(obj, depth + 1)
            if ot is None:
                return None
            if ot[0] == "class":
                return self.tr.field_ty(ot[1], prop)
            if ot[0] == "ns":
                return self.tr.value_ty(self.tr.resolve_export(ot[1], prop))
            return None
        if t == "subscript_expression":
            ot = self.infer(expr.child_by_field_name("object"), depth + 1)
            return ot[1] if ot and ot[0] in ("elem", "map") else None
        if t == "call_expression":
            return self.call_result(expr, depth)
        if t == "binary_expression":
            op = next((c for c in expr.children if not c.is_named), None)
            if op is not None and op.type in ("??", "||"):
                return self.infer(expr.child_by_field_name("left"), depth + 1) or self.infer(
                    expr.child_by_field_name("right"), depth + 1)
            return None
        if t == "ternary_expression":
            return self.infer(expr.child_by_field_name("consequence"), depth + 1) or self.infer(
                expr.child_by_field_name("alternative"), depth + 1)
        return None

    def call_result(self, call: Any, depth: int) -> Any:
        fn = call.child_by_field_name("function")
        if fn is None:
            return None
        if fn.type == "identifier":
            if self.lookup(_text(fn)) is not None:
                return None
            return self.tr.return_ty(self.tr.bind_module_name(self.m, _text(fn)))
        if fn.type == "member_expression":
            obj, prop = fn.child_by_field_name("object"), _text(fn.child_by_field_name("property"))
            ot = self.infer(obj, depth + 1)
            if ot is None:
                return None
            if ot[0] in ("class", "static"):
                return self.tr.method_return(ot[1], prop)
            if ot[0] == "ns":
                return self.tr.return_ty(self.tr.resolve_export(ot[1], prop))
            if ot[0] == "elem":
                if prop in _ELEM_RESULTS:
                    return ot[1]
                return ot if prop in _SAME_RESULTS else (ot if prop == "values" else None)
            if ot[0] == "map":
                if prop == "get":
                    return ot[1]
                return ("elem", ot[1]) if prop == "values" else None
        return None

    def class_value(self, ref: Any) -> ClassInfo | None:
        """The class a value expression (`C`, `ns.C`) names, honouring local shadowing."""
        if ref is None:
            return None
        if ref.type == "identifier":
            if self.lookup(_text(ref)) is not None:
                return None
            return self.tr.class_named(self.m, ref)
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
        if fn.type == "identifier":
            if self.lookup(_text(fn)) is not None:
                self.tr.stats["skip:local"] += 1
                return None, ""
            return self.node_of(self.tr.bind_module_name(self.m, _text(fn)))
        if fn.type == "member_expression":
            obj, prop = fn.child_by_field_name("object"), _text(fn.child_by_field_name("property"))
            if obj is not None and obj.type == "super":
                base = self.tr.base_of(self.cls()) if self.cls() else None
                r = self.tr.method_of(base, prop) if base else None
                return (r[1], "receiver_method") if r else (None, "")
            ot = self.infer(obj)
            if ot is None:
                return None, ""
            if ot[0] == "class":
                r = self.tr.method_of(ot[1], prop)
                return (r[1], "receiver_method") if r else (None, "")
            if ot[0] == "static":
                r = self.tr.method_of(ot[1], prop)
                return (r[1], self._tier(ot[1].module)) if r else (None, "")
            if ot[0] == "ns":
                return self.node_of(self.tr.resolve_export(ot[1], prop))
            if ot[0] == "obj" and prop in ot[2]:
                return ot[1], "receiver_method"
        return None, ""

    def call(self, node: Any) -> None:
        fn = node.child_by_field_name("function")
        if fn is None:
            return
        fn = _unwrap(fn)
        if fn.type == "super":
            c = self.cls()
            base = self.tr.base_of(c) if c is not None else None
            if base is not None:
                self.edge(node, base.node_id, self._tier(base.module), "super")
            return
        if fn.type == "member_expression":
            prop = _text(fn.child_by_field_name("property"))
            obj = fn.child_by_field_name("object")
            if prop in ("call", "apply") and obj is not None:
                target, tier = self._resolved(_unwrap(obj))
                if target is not None and self.kinds.get(target, NodeKind.FUNCTION) != NodeKind.CLASS:
                    self.edge(node, target, tier, "call")
                    return
            ot = self.infer(obj)
            if ot and ot[0] in ("elem", "map") and prop in _ELEM_CALLBACKS | {"forEach"}:
                args = node.child_by_field_name("arguments")
                for a in args.named_children if args is not None else ():
                    if a.type in _FUNCTIONS:
                        self.pending[(a.start_byte, a.end_byte)] = [ot[1]]
                        break
        target, tier = self._resolved(fn)
        if fn.type == "identifier":
            self.note_site(node, _text(fn), target)
        if target is not None:
            self.edge(node, target, tier, "call")
        else:
            self.tr.stats["unresolved"] += 1

    def new(self, node: Any) -> None:
        c = self.class_value(_unwrap(node.child_by_field_name("constructor")))
        if c is not None and c.node_id is not None:
            self.edge(node, c.node_id, self._tier(c.module), "new")

    def jsx(self, node: Any) -> None:
        name = node.child_by_field_name("name")
        if name is None or (name.type == "identifier" and not _text(name)[:1].isupper()):
            return
        target, tier = self._resolved(name) if name.type in ("identifier", "member_expression") else (None, "")
        if name.type == "identifier":
            self.note_site(node, _text(name), target)
        if target is not None:
            self.edge(node, target, tier, "jsx", EdgeType.RENDERS)

    def note_site(self, site: Any, name: str, target: str | None) -> None:
        caller = self.owner(site.start_point[0] + 1)
        prev = self.tr.site_names.get((caller, name), "unset")
        if prev == "unset" or prev is None:
            self.tr.site_names[(caller, name)] = target


def trace_ts_calls(graph: KnowledgeGraph, frontend_root: Path, changed_files: set[str] | None = None) -> dict:
    """Add CALLS / RENDERS edges for call sites inside TS/JS files (all files, or only ``changed_files``)."""
    if not frontend_root or not Path(frontend_root).exists():
        return {}
    from pipeline.ts_parser import PARSED

    tracer = TsCallTracer(graph, Path(frontend_root))
    try:
        added = tracer.run(changed_files)
    finally:
        PARSED.clear()  # trees are only shared within one build
        from pipeline import ts_import_resolver as tsr

        tsr.LOADED.clear()
    logger.info("TS call tracer: %d edges (%s)", added, dict(tracer.stats.most_common(12)))
    return {"edges": added, **tracer.stats}
