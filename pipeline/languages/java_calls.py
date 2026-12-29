"""Java calls (L3): call sites collected in the parse pass, resolved against a repository type index.

Parse pass (per file, from the same query matches as the symbols; files are not parsed a second time):
  types     TypeInfo per (package, Outer.Inner): supertypes, type parameters, every field with its declared type,
            methods and constructors (arity, varargs, erased parameter types, return type)
  units     the callers: methods, constructors, field initializers (a constant's own node, else its type) and
            initializer blocks (the type). A call in a lambda or an anonymous/local class belongs to the unit around it.
  locals    per unit, flow-insensitive: parameters, local variables (``var`` takes its initializer's type),
            for-each, catch, try-with-resources and pattern variables; lambda parameters shadow fields
  sites     method invocations, object creations, this(...)/super(...) and method references (`this::m`,
            `Type::m`, `expr::m`, `Type::new`): each with its receiver as a small expression record (IR) and argument
            hints for choosing between overloads (a method reference has none: its arguments are not written)
Resolve pass (``trace_calls``):
  receiver  a local's or parameter's type, a field of the enclosing types (inherited too), a type name (static
            call), a qualified name, a field chain, the return type of a resolved call, a cast, ``new``, this/super
  lookup    the receiver's type, then its supertypes in the repository: the most specific declaration of the name
            with a matching arity (varargs included). Overloads of the same arity are told apart by argument hints
            (literal kinds, declared types); a tie that remains links every tied overload at confidence 0.5. Where none takes so many
            arguments, the one method of the name: Java refuses that call, and whoever changed the method has to find it.
  bare m()  supertypes of an anonymous class around the call, then the enclosing types inside out (with their
            supertypes), then static imports.
Calls on types the repository does not define (the JDK, libraries) are counted, not linked.
"""

from __future__ import annotations

import bisect
import functools
import re
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any, ClassVar

from code_intel.constants import NodeKind
from pipeline.languages.engine import written_at
from pipeline.languages.java_jdk import (
    BOX,
    FUNCTIONAL_ARITY,
    JAVA_LANG,
    JDK_ANY_RETURNS,
    JDK_CONSTANTS,
    JDK_FINAL,
    JDK_STATIC_RETURNS,
    JDK_STRING_RETURNS,
    JDK_SUPERS,
    OBJECT_METHODS,
    UNBOX,
    generic_return,
    lambda_param,
    type_arguments,
    upper_bound,
)

TypeKey = tuple[str, str]  # (package, "Outer.Inner")
# a declared type's text, and the path, scope and type variables it resolves against
_Declared = tuple[str, str, "TypeKey | None", frozenset[str]]

PRIMITIVES = frozenset(["boolean", "byte", "char", "short", "int", "long", "float", "double", "void", "var"])
_IDENT = re.compile(r"[A-Za-z_$][\w$]*")  # a Java name, as a return type's text spells its parts
_SELF = "\x00self"  # field marker: an enum constant, typed as its own enum
_UNKNOWN: tuple = ("unknown",)

_INT_LITERALS = frozenset({"decimal_integer_literal", "hex_integer_literal", "octal_integer_literal", "binary_integer_literal"})
_FLOAT_LITERALS = frozenset({"decimal_floating_point_literal", "hex_floating_point_literal"})
_LITERAL_TYPES = {"I": "int", "L": "long", "D": "double", "F": "float", "C": "char", "B": "boolean", "S": "String"}
_NULL, _LAMBDA = "\x00null", "\x00lambda"  # argument types of `null` and of a lambda / method reference


def _function_hint(a, src: bytes) -> str:
    """The argument hint of a lambda or method reference: ``λ``, and the number of parameters it takes when the source
    says it (a lambda's own; 1 for an array constructor reference such as ``int[]::new``)."""
    if a.type == "method_reference":
        first = a.named_children[0] if a.named_children else None
        return "λ1" if first is not None and first.type == "array_type" and _text(a, src).rstrip().endswith("new") else "λ"
    params = a.child_by_field_name("parameters")
    if params is None:
        return "λ"
    if params.type == "identifier":
        return "λ1"
    return f"λ{sum(c.type in ('formal_parameter', 'spread_parameter', 'identifier') for c in params.named_children)}"


_WIDENING = {"byte": frozenset({"short", "int", "long", "float", "double"}),
             "short": frozenset({"int", "long", "float", "double"}), "char": frozenset({"int", "long", "float", "double"}),
             "int": frozenset({"long", "float", "double"}), "long": frozenset({"float", "double"}),
             "float": frozenset({"double"})}
_ARRAY_SUPERS = frozenset({"Object", "Cloneable", "Serializable"})
_BOOLEAN_OPERATORS = frozenset({"==", "!=", "<", ">", "<=", ">=", "&&", "||"})



def _text(node, source: bytes) -> str:
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


_ANNOTATION = re.compile(r"@[\w.]+(\([^()]*\))?\s*")
_GENERIC = re.compile(r"<[^<>]*>")
_SPACE = re.compile(r"\s+")
_QUALIFIER = re.compile(r"[\w$]+\.(?=[\w$])")


@functools.lru_cache(maxsize=1 << 16)
def strip_type(type_text: str) -> str:
    """A type without type-use annotations, type arguments or spaces: ``java.util.Map<K, V>[]`` -> ``java.util.Map[]``."""
    t = _ANNOTATION.sub("", type_text)
    prev = None
    while prev != t:
        prev, t = t, _GENERIC.sub("", t)
    return _SPACE.sub("", t)


@functools.lru_cache(maxsize=1 << 16)
def erase(type_text: str) -> str:
    """Erased simple type name for an overload key: ``java.util.Map<K, List<V>>[]`` -> ``Map[]``."""
    return _QUALIFIER.sub("", strip_type(type_text))


_erase = erase

_ENUM_METHODS = frozenset({"values", "valueOf", "name", "ordinal", "compareTo", "getDeclaringClass", "describeConstable"})  # java.lang.Enum


@dataclass
class MethodInfo:
    node_id: str
    name: str
    arity: int
    varargs: bool
    params: tuple[str, ...]  # erased simple types
    returns: str | None  # raw return type text
    static: bool
    tparams: frozenset[str]  # its own and its class's
    owner: TypeKey
    path: str
    own_tparams: frozenset[str] = frozenset()  # the method's own: inferred per call, so unknown in return types
    bounds: dict[str, str] = field(default_factory=dict)  # type variable -> leftmost bound (its erasure)


@dataclass
class TypeInfo:
    key: TypeKey
    node_id: str
    path: str
    flavour: str
    superclass: str | None
    interfaces: list[str]
    tparams: frozenset[str]
    bounds: dict[str, str] = field(default_factory=dict)
    fields: dict[str, str] = field(default_factory=dict)  # name -> raw declared type (or _SELF)
    methods: dict[str, list[MethodInfo]] = field(default_factory=lambda: defaultdict(list))
    ctors: list[MethodInfo] = field(default_factory=list)
    params: tuple[str, ...] = ()  # its own type variables, in declaration order


@dataclass
class FileScope:
    path: str
    package: str
    single: dict[str, str]  # simple name -> imported FQN
    on_demand: list[str]  # a.b of import a.b.*
    static_single: dict[str, str]  # member name -> owner FQN (import static a.b.C.m)
    static_on_demand: list[str]  # owner FQNs (import static a.b.C.*)
    # Methods and constructors: Lombok writes them into a class (other processors only add files, javax.annotation.processing.Filer), and
    # one that stands beside a syntax error may be read as none
    hides_some: bool = False


@dataclass
class _Unit:
    start: int
    end: int
    caller: str
    scope: TypeKey
    tparams: frozenset[str]
    env: dict[str, tuple] = field(default_factory=dict)
    parent: _Unit | None = None
    bounds: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class CallSite:
    caller: str
    path: str
    line: int
    kind: str  # call | new | anon | this | super, or a method reference: ref (`recv::m`) | ref_new (`Type::new`)
    name: str  # method name, or the created type's text
    arity: int
    hints: tuple
    recv: tuple | None  # receiver IR (call), None for a bare m()
    scope: TypeKey
    anon: tuple[str, ...]  # supertypes of anonymous classes around the call, innermost first
    tparams: frozenset[str]
    bounds: tuple[tuple[str, str], ...] = ()
    at: tuple[int, ...] = ()  # line and column of the name that is called (`written_at`)


def _created(named) -> Any:
    """The name in the type of ``new a.b.Cart<String>()``: ``Cart``."""
    while named.type in ("generic_type", "scoped_type_identifier", "annotated_type"):
        parts = [c for c in named.named_children if c.type != "type_arguments" and "annotation" not in c.type]
        if not parts:
            break
        named = parts[-1]
    return named


def _type_params(decl, source: bytes) -> dict[str, str]:
    """Type variables declared by ``decl`` -> their leftmost bound (``Object`` if none): the erasure (JLS 4.6)."""
    tp = decl.child_by_field_name("type_parameters")
    if tp is None:
        return {}
    out = {}
    for c in tp.named_children:
        if c.type == "type_parameter":
            ident = next((x for x in c.named_children if x.type in ("type_identifier", "identifier")), None)
            bound = next((x for x in c.named_children if x.type == "type_bound"), None)
            first = next((x for x in bound.named_children if not x.type.endswith("annotation")), None) if bound else None
            if ident is not None:
                out[_text(ident, source)] = _text(first, source) if first is not None else "Object"
    return out


class JavaIndex:
    """The repository's Java types and call sites (filled per file in the parse pass, resolved in trace_calls)."""

    def __init__(self) -> None:
        self.types: dict[TypeKey, list[TypeInfo]] = defaultdict(list)
        self.files: dict[str, FileScope] = {}
        self.sites: list[CallSite] = []
        self.stats: Counter = Counter()
        self._supers: dict[TypeKey, list[TypeKey]] = {}
        self._calls: dict[tuple, tuple[list[MethodInfo], str]] = {}
        self._types_memo: dict[tuple, TypeKey | None] = {}
        self._supers_memo: dict[TypeKey, frozenset[str]] = {}

    # == collection ================================================================================================
    def add_file(self, path: str, package: str, facts, defs_with_ids: list[tuple[Any, str, dict]], source: bytes) -> list[TypeInfo]:
        """Index one parsed file: ``defs_with_ids`` holds (definition, node id, node metadata) per symbol."""
        from pipeline.languages.java import TYPE_DECLS, JavaImport, _param_types

        single, on_demand, static_single, static_on_demand = {}, [], {}, []
        for imp in facts.imports:
            imp: JavaImport
            if imp.static and imp.on_demand:
                static_on_demand.append(imp.name)
            elif imp.static:
                owner, _, member = imp.name.rpartition(".")
                static_single.setdefault(member, owner)
            elif imp.on_demand:
                on_demand.append(imp.name)
            else:
                single.setdefault(imp.name.rsplit(".", 1)[-1], imp.name)
        has_lombok = b"@lombok." in source or any(name.split(".")[0] == "lombok" for name in (*single.values(), *on_demand))
        self.files[path] = FileScope(path, package, single, on_demand, static_single, static_on_demand, has_lombok or facts.has_error)

        infos: dict[int, TypeInfo] = {}  # type declaration start byte -> info
        chain_bounds: dict[int, dict[str, str]] = {}
        for d, nid, _meta in defs_with_ids:
            if d.decl.type not in TYPE_DECLS:
                continue
            local = ".".join([_text(o.child_by_field_name("name"), source) for o in d.owners] + [d.name])
            sup = d.decl.child_by_field_name("superclass")
            ifaces = d.decl.child_by_field_name("interfaces") or next(
                (c for c in d.decl.children if c.type == "extends_interfaces"), None)
            tl = next((c for c in ifaces.named_children if c.type == "type_list"), None) if ifaces is not None else None
            own = _type_params(d.decl, source)
            bounds = {**(chain_bounds.get(d.owners[-1].start_byte, {}) if d.owners else {}), **own}
            info = TypeInfo(
                key=(package, local), node_id=nid, path=path, flavour=d.flavour,
                superclass=_text(sup.named_children[0], source) if sup is not None and sup.named_children else None,
                interfaces=[_text(t, source) for t in tl.named_children] if tl is not None else [],
                tparams=frozenset(bounds), bounds=bounds, params=tuple(own),
            )
            self.types[info.key].append(info)
            infos[d.decl.start_byte] = info
            chain_bounds[d.decl.start_byte] = bounds

        constant_ids: dict[tuple[int, str], str] = {}
        units: list[_Unit] = []
        for d, nid, meta in defs_with_ids:
            owner = infos.get(d.owners[-1].start_byte) if d.owners else None
            if d.decl.type in TYPE_DECLS:
                info = infos[d.decl.start_byte]
                units.append(_Unit(d.decl.start_byte, d.decl.end_byte, nid, info.key, info.tparams, bounds=info.bounds))
                continue
            if owner is None:
                continue
            if d.kind == NodeKind.CONSTANT:
                if d.flavour == "enum_constant":  # calls in its arguments and its class body are the constant's
                    owner.fields[d.name] = _SELF
                    units.append(_Unit(d.decl.start_byte, d.decl.end_byte, nid, owner.key, owner.tparams,
                                       bounds=owner.bounds))
                else:
                    constant_ids[(d.decl.start_byte, d.name)] = nid
                continue
            words = meta.get("modifiers", ())
            params = d.decl.child_by_field_name("parameters")
            ptypes = tuple(_param_types(params, source)) if params is not None else ()
            rtype = d.decl.child_by_field_name("type")
            mtp = _type_params(d.decl, source)
            mbounds = {**owner.bounds, **mtp}
            mi = MethodInfo(
                node_id=nid, name=d.name, arity=len(ptypes), varargs=bool(ptypes) and ptypes[-1].endswith("..."),
                params=ptypes, returns=_text(rtype, source) if rtype is not None else None,
                static="static" in words, tparams=frozenset(mbounds), owner=owner.key, path=path,
                own_tparams=frozenset(mtp), bounds=mbounds,
            )
            if d.flavour == "constructor":
                if d.decl.type == "compact_constructor_declaration":  # the record's canonical constructor
                    comps = d.owners[-1].child_by_field_name("parameters")
                    ctypes = tuple(_param_types(comps, source)) if comps is not None else ()
                    mi.arity, mi.params = len(ctypes), ctypes
                owner.ctors.append(mi)
            else:
                owner.methods[d.name].append(mi)
            units.append(_Unit(d.decl.start_byte, d.decl.end_byte, nid, owner.key, mi.tparams, bounds=mbounds))

        for fdecl, owners in facts.fields:
            owner = infos.get(owners[-1].start_byte)
            if owner is None:
                continue
            tnode = fdecl.child_by_field_name("type")
            ttext = _text(tnode, source) if tnode is not None else ""
            first = None
            for vd in fdecl.children_by_field_name("declarator"):
                nn = vd.child_by_field_name("name")
                if nn is None:
                    continue
                name = _text(nn, source)
                first = first or name
                dims = vd.child_by_field_name("dimensions")
                owner.fields.setdefault(name, ttext + (_text(dims, source).replace(" ", "") if dims is not None else ""))
            caller = constant_ids.get((fdecl.start_byte, first or ""), owner.node_id)
            units.append(_Unit(fdecl.start_byte, fdecl.end_byte, caller, owner.key, owner.tparams, bounds=owner.bounds))
        from pipeline.languages.java import owners_of

        for init in facts.inits:
            owners = owners_of(init)
            owner = infos.get(owners[-1].start_byte) if owners else None
            if owner is not None:
                units.append(_Unit(init.start_byte, init.end_byte, owner.node_id, owner.key, owner.tparams,
                                   bounds=owner.bounds))

        if not units:
            return list(infos.values())
        units.sort(key=lambda u: (u.start, -u.end))
        stack: list[_Unit] = []
        for u in units:
            while stack and not (stack[-1].start <= u.start and u.end <= stack[-1].end):
                stack.pop()
            u.parent = stack[-1] if stack else None
            stack.append(u)
        starts = [u.start for u in units]

        def unit_at(pos: int) -> _Unit | None:
            i = bisect.bisect_right(starts, pos) - 1
            u = units[i] if i >= 0 else None
            while u is not None and not (u.start <= pos < u.end):
                u = u.parent
            return u

        for kind, node in sorted(facts.decls, key=lambda kn: kn[1].start_byte):
            u = unit_at(node.start_byte)
            if u is not None:
                self._bind(kind, node, u, source)
        anon_bodies = []  # (start, end, supertype text) of the anonymous classes in the file
        for kind, node in facts.sites:
            if kind == "new":
                body = next((c for c in node.children if c.type == "class_body"), None)
                tnode = node.child_by_field_name("type")
                if body is not None and tnode is not None:
                    anon_bodies.append((body.start_byte, body.end_byte, _text(tnode, source)))
        anon_bodies.sort(reverse=True)  # innermost (latest start) first
        for kind, node in facts.sites:
            u = unit_at(node.start_byte)
            if u is None:
                self.stats["outside_members"] += 1
                continue
            pos = node.start_byte
            anon = tuple(t for s, e, t in anon_bodies if s <= pos < e and s >= u.start) if anon_bodies else ()
            site = self._site(kind, node, u, path, source, anon)
            if site is not None:
                self.sites.append(site)
        return list(infos.values())

    # -- local types -----------------------------------------------------------------------------------------------
    def _typed(self, type_text: str, u: _Unit) -> tuple:
        """A declared type; a type variable (``T``, ``T[]``) stands for its bound, which is what Java checks calls
        on it against (a ``T extends Appendable`` value takes ``append``, and only overloads that accept it)."""
        t = _erase(type_text)
        base = t.rstrip("[]")
        if base in u.tparams:
            return ("typed", u.bounds.get(base, "Object") + t[len(base):])
        return ("typed", type_text)

    def _bind(self, kind: str, n, u: _Unit, src: bytes) -> None:
        env = u.env
        if kind in ("local", "resource"):
            tnode = n.child_by_field_name("type")
            raw = _text(tnode, src) if tnode is not None else "var"
            decls = n.children_by_field_name("declarator") if kind == "local" else [n]
            for vd in decls:
                nn = vd.child_by_field_name("name")
                if nn is None:
                    continue
                dims = vd.child_by_field_name("dimensions")
                if raw == "var":
                    value = vd.child_by_field_name("value")
                    env[_text(nn, src)] = self._ir(value, u, src) if value is not None else _UNKNOWN
                else:
                    env[_text(nn, src)] = self._typed(raw + (_text(dims, src).replace(" ", "") if dims is not None else ""), u)
        elif kind == "param":
            if n.type == "spread_parameter":
                tnode = next((x for x in n.named_children if x.type not in ("modifiers", "variable_declarator")), None)
                vd = next((x for x in n.named_children if x.type == "variable_declarator"), None)
                nn = vd.child_by_field_name("name") if vd is not None else None
                if tnode is not None and nn is not None:
                    env[_text(nn, src)] = self._typed(_text(tnode, src) + "[]", u)
                return
            tnode, nn = n.child_by_field_name("type"), n.child_by_field_name("name")
            if tnode is not None and nn is not None:
                dims = n.child_by_field_name("dimensions")
                env[_text(nn, src)] = self._typed(_text(tnode, src) + (_text(dims, src).replace(" ", "") if dims is not None else ""), u)
        elif kind == "catch":
            nn = n.child_by_field_name("name")
            ct = next((c for c in n.children if c.type == "catch_type"), None)
            if nn is not None:
                t = _text(ct, src) if ct is not None else ""
                env[_text(nn, src)] = _UNKNOWN if "|" in t or not t else self._typed(t, u)
        elif kind == "foreach":
            tnode, nn, value = n.child_by_field_name("type"), n.child_by_field_name("name"), n.child_by_field_name("value")
            if tnode is None or nn is None:
                return
            raw = _text(tnode, src)
            if raw == "var":
                coll = self._ir(value, u, src) if value is not None else _UNKNOWN
                env[_text(nn, src)] = ("typed", coll[1][:-2]) if coll[0] == "typed" and coll[1].endswith("[]") else _UNKNOWN
            else:
                env[_text(nn, src)] = self._typed(raw, u)
        elif kind == "lambda":
            params = n.child_by_field_name("parameters")
            if params is None:
                return
            names = [params] if params.type == "identifier" else [c for c in params.named_children if c.type == "identifier"] if params.type == "inferred_parameters" else []
            call = self._lambda_call(n, u, src)
            for i, c in enumerate(names):
                ir = ("lambda_param", call[0], call[1], i) if call is not None else _UNKNOWN
                old = env.get(_text(c, src))
                if old is None:
                    env[_text(c, src)] = ir
                elif old[0] == "lambda_param" and old != ir:  # one name, two lambdas: the flat env cannot tell them apart
                    env[_text(c, src)] = _UNKNOWN
        elif kind == "instanceof":
            nn, right = n.child_by_field_name("name"), n.child_by_field_name("right")
            if nn is not None and right is not None:
                env[_text(nn, src)] = self._typed(_text(right, src), u)

    def _lambda_call(self, lam, u: _Unit, src: bytes) -> tuple[tuple, int] | None:
        """(the call a lambda is an argument of, its argument index), or None when it is not a call's argument."""
        args = lam.parent
        if args is None or args.type != "argument_list":
            return None
        call = args.parent
        if call is None or call.type != "method_invocation":
            return None
        index = [a.id for a in args.named_children if not a.type.endswith("comment")].index(lam.id)
        return self._ir(call, u, src), index

    # -- receiver expressions ------------------------------------------------------------------------------------
    def _dotted(self, n, src: bytes) -> str | None:
        """``a.b.C`` for a field access made only of identifiers, else None."""
        parts = []
        while n.type == "field_access":
            f = n.child_by_field_name("field")
            if f is None or f.type != "identifier":
                return None
            parts.append(_text(f, src))
            n = n.child_by_field_name("object")
            if n is None:
                return None
        if n.type != "identifier":
            return None
        parts.append(_text(n, src))
        return ".".join(reversed(parts))

    def _args(self, n, u: _Unit, src: bytes) -> tuple[int, tuple]:
        args = n.child_by_field_name("arguments")
        if args is None:
            return 0, ()
        hints = []
        for a in args.named_children:
            if a.type.endswith("comment"):
                continue
            hints.append(self._hint(a, u, src))
        return len(hints), tuple(hints)

    def _hint(self, a, u: _Unit, src: bytes):
        t = a.type
        if t == "unary_expression" and a.named_children:
            a, t = a.named_children[-1], a.named_children[-1].type
        if t in _INT_LITERALS:
            return "L" if _text(a, src)[-1:] in "lL" else "I"
        if t in _FLOAT_LITERALS:
            return "F" if _text(a, src)[-1:] in "fF" else "D"
        if t == "character_literal":
            return "C"
        if t in ("string_literal", "text_block"):
            return "S"
        if t in ("true", "false"):
            return "B"
        if t == "null_literal":
            return "N"
        if t in ("lambda_expression", "method_reference"):
            return _function_hint(a, src)
        return self._ir(a, u, src)

    def _ir(self, n, u: _Unit, src: bytes) -> tuple:
        t = n.type
        if t == "identifier":
            name = _text(n, src)
            return u.env.get(name) or ("name", name)
        if t == "this":
            return ("this",)
        if t == "super":
            return ("super",)
        if t == "field_access":
            dotted = self._dotted(n, src)
            if dotted is not None and dotted.split(".", 1)[0] not in u.env:
                return ("qname", dotted)
            obj, fld = n.child_by_field_name("object"), n.child_by_field_name("field")
            if obj is None or fld is None:
                return _UNKNOWN
            if fld.type == "this":  # Outer.this
                return ("typed", _text(obj, src))
            return ("field", self._ir(obj, u, src), _text(fld, src))
        if t == "method_invocation":
            obj, name = n.child_by_field_name("object"), n.child_by_field_name("name")
            arity, hints = self._args(n, u, src)
            return ("call", self._ir(obj, u, src) if obj is not None else None, _text(name, src), arity, hints)
        if t == "object_creation_expression":
            tnode = n.child_by_field_name("type")
            return self._typed(_text(tnode, src), u) if tnode is not None else _UNKNOWN
        if t == "cast_expression":
            tnode = n.child_by_field_name("type")
            return self._typed(_text(tnode, src), u) if tnode is not None else _UNKNOWN
        if t == "parenthesized_expression" and n.named_children:
            return self._ir(n.named_children[0], u, src)
        if t in ("string_literal", "text_block"):
            return ("typed", "String")
        if t == "array_access":
            arr = n.child_by_field_name("array")
            base = self._ir(arr, u, src) if arr is not None else _UNKNOWN
            if base[0] == "typed" and base[1].endswith("[]"):
                return ("typed", base[1][:-2])
            return _UNKNOWN
        if t == "scoped_identifier":
            return ("qname", re.sub(r"\s+", "", _text(n, src)))
        if t == "array_creation_expression":
            tnode = n.child_by_field_name("type")
            dims = sum(_text(c, src).count("[") for c in n.children if c.type in ("dimensions_expr", "dimensions"))
            return self._typed(_text(tnode, src) + "[]" * dims, u) if tnode is not None and dims else _UNKNOWN
        if t == "class_literal":
            return ("typed", "Class")
        if t == "ternary_expression":  # typed by a branch that is not `null` (`x == null ? null : x.name()`)
            for f in ("consequence", "alternative"):
                branch = n.child_by_field_name(f)
                if branch is not None and branch.type != "null_literal":
                    ir = self._ir(branch, u, src)
                    if ir != _UNKNOWN:
                        return ir
            return _UNKNOWN
        if t == "binary_expression":
            op = n.child_by_field_name("operator")
            op = _text(op, src) if op is not None else ""
            if op in _BOOLEAN_OPERATORS:
                return ("typed", "boolean")
            if op == "+" and any(self._ir(c, u, src) == ("typed", "String") for c in
                                 (n.child_by_field_name("left"), n.child_by_field_name("right")) if c is not None):
                return ("typed", "String")
            return _UNKNOWN
        if t == "instanceof_expression":
            return ("typed", "boolean")
        return _UNKNOWN

    def _site(self, kind: str, n, u: _Unit, path: str, src: bytes, anon: tuple[str, ...]) -> CallSite | None:
        if kind == "ref":
            return self._reference_site(n, u, path, src, anon)
        if kind == "call":
            name = n.child_by_field_name("name")
            if name is None:
                return None
            obj = n.child_by_field_name("object")
            arity, hints = self._args(n, u, src)
            recv = self._ir(obj, u, src) if obj is not None else None
            return CallSite(u.caller, path, name.start_point[0] + 1, "call", _text(name, src), arity, hints, recv,
                            u.scope, anon, u.tparams, tuple(u.bounds.items()), tuple(written_at(name, src)))
        if kind == "new":
            tnode = n.child_by_field_name("type")
            if tnode is None:
                return None
            arity, hints = self._args(n, u, src)
            # `new T(..) { .. }` creates an anonymous subclass whose implicit constructor calls T's: kept apart as
            # kind "anon" because SCIP attributes the creation to the anonymous class, not to T's constructor
            kind = "anon" if any(c.type == "class_body" for c in n.children) else "new"
            return CallSite(u.caller, path, tnode.start_point[0] + 1, kind, _text(tnode, src), arity, hints, None,
                            u.scope, anon, u.tparams, tuple(u.bounds.items()), tuple(written_at(_created(tnode), src)))
        ctor = n.child_by_field_name("constructor")
        if ctor is None:
            return None
        arity, hints = self._args(n, u, src)
        return CallSite(u.caller, path, n.start_point[0] + 1, ctor.type, ctor.type, arity, hints, None, u.scope,
                        anon, u.tparams, tuple(u.bounds.items()), tuple(written_at(ctor, src)))

    def _reference_site(self, n, u: _Unit, path: str, src: bytes, anon: tuple[str, ...]) -> CallSite | None:
        """`recv::m` or `Type::new` (JLS 15.13): a call whose arguments are not written (arity -1), at the line of the
        method's name, where the indexer puts its reference."""
        left, last = n.children[0], n.children[-1]
        bounds, at = tuple(u.bounds.items()), tuple(written_at(last, src))
        if last.type == "new":
            return CallSite(u.caller, path, last.start_point[0] + 1, "ref_new", _text(left, src), -1, (), None, u.scope,
                            anon, u.tparams, bounds, at)
        if last.type != "identifier":
            return None
        return CallSite(u.caller, path, last.start_point[0] + 1, "ref", _text(last, src), -1, (),
                        self._ir(left, u, src), u.scope, anon, u.tparams, bounds, at)

    # == resolution ================================================================================================
    def info(self, key: TypeKey | None, near: str = "") -> TypeInfo | None:
        infos = self.types.get(key) if key is not None else None
        if not infos:
            return None
        if len(infos) == 1 or not near:
            return infos[0]
        return max(infos, key=lambda i: _common_prefix(i.path, near))

    @staticmethod
    def outer_of(key: TypeKey) -> TypeKey | None:
        pkg, local = key
        return (pkg, local.rsplit(".", 1)[0]) if "." in local else None

    def resolve_type(self, type_text: str | None, path: str, scope: TypeKey | None,
                     tparams: frozenset[str] = frozenset()) -> TypeKey | None:
        """The repository type a type name denotes where it is written (``scope``: the enclosing type), or None."""
        if not type_text:
            return None
        memo = (type_text, path, scope, tparams)
        if memo in self._types_memo:
            return self._types_memo[memo]
        out = self._types_memo[memo] = self._resolve_type(strip_type(type_text), path, scope, tparams)
        return out

    def _resolve_type(self, t: str, path: str, scope: TypeKey | None, tparams: frozenset[str]) -> TypeKey | None:
        if not t or t.endswith(("]", "...")) or t in PRIMITIVES or t.split(".", 1)[0] in tparams:
            return None
        parts = t.split(".")
        if len(parts) > 1:
            for i in range(len(parts) - 1, 0, -1):
                key = (".".join(parts[:i]), ".".join(parts[i:]))
                if key in self.types:
                    return key
        base = self._simple(parts[0], path, scope)
        if base is None or len(parts) == 1:
            return base
        key = (base[0], base[1] + "." + ".".join(parts[1:]))
        return key if key in self.types else None

    def _simple(self, name: str, path: str, scope: TypeKey | None) -> TypeKey | None:
        k = scope
        while k is not None:  # member types of the enclosing types, and the enclosing types themselves
            if k[1] == name or k[1].endswith("." + name):
                return k
            cand = (k[0], f"{k[1]}.{name}")
            if cand in self.types:
                return cand
            for sk in self.supertypes(k):  # inherited member types
                cand = (sk[0], f"{sk[1]}.{name}")
                if cand in self.types:
                    return cand
            k = self.outer_of(k)
        fs = self.files.get(path)
        if fs is None:
            return None
        fq = fs.single.get(name)
        if fq is not None:
            parts = fq.split(".")
            for i in range(len(parts) - 1, 0, -1):
                key = (".".join(parts[:i]), ".".join(parts[i:]))
                if key in self.types:
                    return key
            return None  # imported from outside the repository: shadows same-package names
        if (fs.package, name) in self.types:
            return (fs.package, name)
        for pkg in fs.on_demand:
            if (pkg, name) in self.types:
                return (pkg, name)
            parts = pkg.split(".")  # import a.b.C.* (member types of C)
            for i in range(len(parts) - 1, 0, -1):
                key = (".".join(parts[:i]), ".".join(parts[i:]) + "." + name)
                if key in self.types:
                    return key
        return None

    def supertypes(self, key: TypeKey) -> list[TypeKey]:
        if key in self._supers:
            return self._supers[key]
        self._supers[key] = []  # cycle guard
        info = self.info(key)
        out: list[TypeKey] = []
        if info is not None:
            outer = self.outer_of(key)
            for text in ([info.superclass] if info.superclass else []) + info.interfaces:
                sk = self.resolve_type(text, info.path, outer, info.tparams) or self.resolve_type(text, info.path, None)
                if sk is not None and sk != key:
                    out.append(sk)
        self._supers[key] = out
        return out

    def _hierarchy(self, key: TypeKey) -> list[TypeKey]:
        seen, order, queue = set(), [], [key]
        while queue and len(order) < 64:
            k = queue.pop(0)
            if k in seen:
                continue
            seen.add(k)
            order.append(k)
            queue.extend(self.supertypes(k))
        return order

    def lookup(self, key: TypeKey, name: str, arity: int, hints: tuple, site: CallSite) -> list[MethodInfo]:
        """Overload resolution over the methods named ``name`` that ``key`` declares or inherits."""
        cands = [m for m in self.named(key, name, site) if _arity_ok(m, arity)]
        return self._pick(cands, hints, site) if cands else []

    def _refused(self, key: TypeKey, name: str, arity: int, site: CallSite) -> list[MethodInfo]:
        """The one method of the name where none takes so many arguments: Java looks for the name first and refuses the call then (JLS 15.12.1).
        Whoever changes a method finds who has to change with it. Nothing where the type can have another one that no file of the project shows."""
        found = self.named(key, name, site)
        if len(found) != 1 or name in OBJECT_METHODS or not self._is_known(key, site):
            return []
        flavours = {info.flavour for k in self._hierarchy(key) if (info := self.info(k, site.path)) is not None}
        by_itself = ("enum" in flavours and name in _ENUM_METHODS) or ("record" in flavours and arity == 0)
        return [] if by_itself else found

    def _is_known(self, key: TypeKey, site: CallSite) -> bool:
        """Whether files of the project show all methods that a type has: none comes from a base outside of it, or is hidden in its file."""
        for k in self._hierarchy(key):
            info = self.info(k, site.path)
            if info is None or len(self.supertypes(k)) != len(info.interfaces) + (info.superclass is not None) or self._hides_some(info):
                return False
        return True

    def _hides_some(self, info: TypeInfo) -> bool:
        file = self.files.get(info.path)
        return file is None or file.hides_some

    def _around(self, key: TypeKey | None) -> Iterator[TypeKey]:
        """The type and those that it stands in, the innermost first."""
        while key is not None:
            yield key
            key = self.outer_of(key)

    def named(self, key: TypeKey, name: str, site: CallSite) -> list[MethodInfo]:
        """The methods named ``name`` that ``key`` declares or inherits, most derived first: an override hides the
        declaration it overrides."""
        out, seen = [], set()
        for k in self._hierarchy(key):
            info = self.info(k, site.path)
            for m in info.methods.get(name, ()) if info is not None else ():
                if m.params not in seen:
                    seen.add(m.params)
                    out.append(m)
        return out

    def field_type(self, key: TypeKey, name: str, site: CallSite) -> TypeKey | None:
        found = self._field_decl(key, name, site)
        if found is None:
            return None
        text, info = found
        return info.key if text == info.key[1] else self.resolve_type(text, info.path, info.key)

    # -- overload resolution (JLS 15.12.2: applicability by phase, then the most specific method) ----------------
    def _pick(self, cands: list[MethodInfo], hints: tuple, site: CallSite) -> list[MethodInfo]:
        if len(cands) == 1:
            return cands
        args = [self.arg_type(h, site) for h in hints]
        viable = []  # (phase, score, method, the parameter types it is applied with)
        for m in cands:
            best = None
            for params, expanded in self._param_forms(m, len(args)):
                r = self._applicable(m, params, args, expanded)
                if r is not None and (best is None or r[:2] < best[:2]):
                    best = (*r, params)
            if best is not None:
                viable.append((best[0], -best[1], m, best[2]))
        if not viable:
            return cands  # what we know of the argument types fits no overload: keep the tie (ambiguous)
        phase = min(v[0] for v in viable)
        viable = [v for v in viable if v[0] == phase]
        if len(viable) > 1:
            viable = [v for v in viable if not any(o is not v and self._more_specific(o, v) and not
                                                   self._more_specific(v, o) for o in viable)]
        if len(viable) > 1:
            top = min(v[1] for v in viable)
            viable = [v for v in viable if v[1] == top]
        return [v[2] for v in viable]

    @staticmethod
    def _param_forms(m: MethodInfo, n: int) -> list[tuple[list[str], bool]]:
        """Parameter types per argument position: as declared, and (varargs) with the array expanded."""
        params = [_bound_of(p[:-3] + "[]" if p.endswith("...") else p, m) for p in m.params]
        forms = []
        if n == m.arity:
            forms.append((params, False))
        if m.varargs and n >= m.arity - 1:
            elem = params[-1][:-2]
            forms.append((params[:-1] + [elem] * (n - m.arity + 1), True))
        return forms

    def _applicable(self, m: MethodInfo, params: list[str], args: list, expanded: bool) -> tuple[int, int] | None:
        phase, score = 3 if expanded else 1, 0
        for a, p in zip(args, params):
            c = self._compat(a, p, m)
            if c is None:
                return None
            if c[0] == 2 and phase < 2:
                phase = 2
            score += c[1]
        return phase, score

    def _compat(self, a: str | None, p: str, m: MethodInfo) -> tuple[int, int] | None:
        """How argument type ``a`` passes to parameter ``p``: (1 strict | 2 boxing, score), None when it cannot."""
        if a is None:
            return 1, 0
        if a == _NULL:
            return None if p in PRIMITIVES else (1, 1)
        if a.startswith(_LAMBDA):  # a lambda or method reference: any functional type, of its arity when it says one
            if p in PRIMITIVES or p in UNBOX or p in ("String", "Object") or p.endswith("]"):
                return None
            n, arity = a[len(_LAMBDA):], FUNCTIONAL_ARITY.get(p)
            return None if n and arity is not None and int(n) != arity else (1, 0)
        if a == p:
            return 1, 3
        if a == "Object" and p not in PRIMITIVES:  # only an Object parameter accepts a value typed Object
            return None
        ap, pp = a in PRIMITIVES, p in PRIMITIVES
        if ap and pp:
            return (1, 2) if p in _WIDENING.get(a, ()) else None
        if ap:  # boxing, then widening reference conversion
            box = BOX.get(a)
            if p == box:
                return 2, 2
            return (2, 1) if p in JDK_SUPERS.get(box, ()) else None
        if pp:  # unboxing, then widening primitive conversion
            prim = UNBOX.get(a)
            if prim is None:
                return None
            return (2, 2) if prim == p else (2, 1) if p in _WIDENING.get(prim, ()) else None
        if a.endswith("]") or p.endswith("]"):
            if not a.endswith("]"):
                return None
            if not p.endswith("]"):
                return (1, 1) if p in _ARRAY_SUPERS else None
            ae, pe = a[:-2], p[:-2]
            if ae in PRIMITIVES or pe in PRIMITIVES:
                return (1, 3) if ae == pe else None
            c = self._compat(ae, pe, m)
            return (1, c[1]) if c is not None else None
        if p == "Object":
            return 1, 1
        if p in JDK_FINAL and self._jdk(p, m.path) is not None:  # nothing else is ever a String, Integer, ..
            return None
        jdk = self._jdk(a, m.path)
        if jdk is not None:  # closed world: a JDK type's supertypes are all known
            return (1, 2) if p in jdk else None
        supers = self._supernames(a, m.path, None)
        p_in_repo = self.resolve_type(p, m.path, m.owner, m.tparams) is not None
        if supers is not None:
            if p in supers:
                return 1, 2
            return None if p_in_repo else (1, 0)  # an external p may be a supertype of an external supertype
        return None if p_in_repo else (1, 0)  # an external type is never a subtype of a repository type

    def _more_specific(self, x: tuple, y: tuple) -> bool:
        """Every parameter of overload ``x`` (as applied) is a subtype of ``y``'s at the same position."""
        return all(self._subtype(px, py, x[2]) for px, py in zip(x[3], y[3], strict=False))

    def _subtype(self, a: str, b: str, m: MethodInfo) -> bool:
        if a == b:
            return True
        if a in PRIMITIVES or b in PRIMITIVES:
            return a in PRIMITIVES and b in _WIDENING.get(a, ())
        if a.endswith("]") or b.endswith("]"):
            if not a.endswith("]"):
                return False
            if not b.endswith("]"):
                return b in _ARRAY_SUPERS
            ae, be = a[:-2], b[:-2]
            return ae == be or (ae not in PRIMITIVES and be not in PRIMITIVES and self._subtype(ae, be, m))
        if b == "Object":
            return True
        jdk = self._jdk(a, m.path)
        if jdk is not None:
            return b in jdk
        supers = self._supernames(a, m.path, m.owner)
        return supers is not None and b in supers

    def _jdk(self, name: str, path: str) -> frozenset[str] | None:
        """The supertypes of ``name`` if, where ``path`` uses it, it is a JDK type: java.lang, or imported from
        java./javax., or (with no single-type import of it) not a repository type and the file imports java.*
        on demand. A repository or third-party type with a JDK name (``Matcher``, ``Type``) is never matched."""
        supers = JDK_SUPERS.get(name)
        if supers is None:
            return None
        fs = self.files.get(path)
        fq = fs.single.get(name) if fs is not None else None
        if fq is not None:
            return supers if fq.startswith(("java.", "javax.")) else None
        if self.resolve_type(name, path, None) is not None:
            return None
        if name in JAVA_LANG or (fs is not None and any(p.startswith("java.") for p in fs.on_demand)):
            return supers
        return None

    def _supernames(self, type_text: str, path: str, scope: TypeKey | None) -> frozenset[str] | None:
        """Simple names of a repository type and of all its supertypes (declared external ones included)."""
        key = self.resolve_type(type_text, path, scope)
        if key is None:
            return None
        hit = self._supers_memo.get(key)
        if hit is None:
            names = set()
            for k in self._hierarchy(key):
                names.add(k[1].rsplit(".", 1)[-1])
                info = self.info(k)
                if info is not None:
                    for t in ([info.superclass] if info.superclass else []) + info.interfaces:
                        names.update(JDK_SUPERS.get(erase(t), (erase(t),)))
            names.add("Object")
            hit = self._supers_memo[key] = frozenset(names)
        return hit

    # -- argument types ------------------------------------------------------------------------------------------
    def arg_type(self, hint, site: CallSite) -> str | None:
        """Erased simple type of a call argument (``int``, ``String[]``, ``Cart``), or None when unknown."""
        if isinstance(hint, str):
            return _NULL if hint == "N" else _LAMBDA + hint[1:] if hint.startswith("λ") else _LITERAL_TYPES.get(hint)
        return self.value_type(hint, site)

    def value_type(self, ir: tuple | None, site: CallSite) -> str | None:
        if ir is None:
            return None
        kind = ir[0]
        if kind == "typed":
            t = erase(ir[1])
            base = t.rstrip("[]")
            if base in site.tparams:
                return erase(dict(site.bounds).get(base, "Object")) + t[len(base):]
            return None if base == "var" else t
        if kind == "this":
            return site.scope[1].rsplit(".", 1)[-1]
        if kind == "name":
            k = site.scope
            while k is not None:
                ft = self._field_text(k, ir[1], site)
                if ft is not None:
                    return ft
                k = self.outer_of(k)
            return None
        if kind == "qname":
            prefix, _, last = ir[1].rpartition(".")
            const = JDK_CONSTANTS.get((prefix, last))
            if const is not None:
                return const
            base, _ = self.eval(("qname", prefix) if "." in prefix else ("name", prefix), site)
            return self._field_text(base, last, site) if base is not None else None
        if kind == "field":
            if ir[2] == "length":
                bt = self.value_type(ir[1], site)
                if bt is not None and bt.endswith("]"):
                    return "int"
            base, _ = self.eval(ir[1], site)
            return self._field_text(base, ir[2], site) if base is not None else None
        if kind == "call":
            targets, _how = self.resolve_call(ir[1], ir[2], ir[3], ir[4], site)
            value = self._declared_call(ir, site)
            if targets or value is not None:
                return erase(value[0]) if value is not None else None
            recv, name = ir[1], ir[2]
            if recv is not None and recv[0] == "name" and (recv[1], name) in JDK_STATIC_RETURNS:
                return JDK_STATIC_RETURNS[(recv[1], name)]
            if recv is not None and (recv == ("name", "String") or self.value_type(recv, site) == "String"):
                return JDK_STRING_RETURNS.get(name) or JDK_ANY_RETURNS.get(name)
            return JDK_ANY_RETURNS.get(name)
        if kind == "lambda_param":
            value = self.declared(ir, site)
            return erase(value[0]) if value is not None else None
        return None

    def _field_text(self, key: TypeKey, name: str, site: CallSite) -> str | None:
        """Erased declared type of field ``name`` of ``key`` or of a supertype; None if not found or generic."""
        found = self._field_decl(key, name, site)
        return erase(found[0]) if found is not None else None

    def _field_decl(self, key: TypeKey, name: str, site: CallSite) -> tuple[str, TypeInfo] | None:
        """(declared type text as seen from the call site, declaring type) of field ``name`` of ``key`` or of a
        supertype. A field typed by its class's type variable has that variable's bound inside the class (where the
        variable is the static type) and is unknown outside it (there the receiver's type argument decides)."""
        for k in self._hierarchy(key):
            info = self.info(k, site.path)
            if info is not None and name in info.fields:
                t = info.fields[name]
                if t == _SELF:
                    return k[1], info
                base = erase(t).rstrip("[]")
                if base in info.tparams:
                    if not self._inside(k, site.scope):
                        return None
                    return info.bounds.get(base, "Object") + erase(t)[len(base):], info
                return t, info
        return None

    def _return_text(self, m: MethodInfo, recv: tuple | None, site: CallSite) -> str | None:
        """Return type of a resolved call as the call site sees it; None when only type arguments would tell.

        The method's own type variables are inferred from each call's arguments: unknown. Its class's type
        variables are their bounds when the call is made inside that class on ``this`` (implicitly or not), and
        unknown on any other receiver (``Pair<String, ?> p; p.getLeft()`` is a String, not the bound Object)."""
        if m.returns is None:
            return None
        t = erase(m.returns)
        base = t.rstrip("[]")
        if base not in m.tparams:
            return m.returns
        if base in m.own_tparams:
            return None
        if (recv is None or recv[0] in ("this", "super")) and self._inside(m.owner, site.scope):
            return m.bounds.get(base, "Object") + t[len(base):]
        return None

    def declared(self, ir: tuple | None, site: CallSite) -> _Declared | None:
        """An expression's declared type with its type arguments, and where it was written, which its names resolve
        against: (text, path, scope, type variables). None when unknown."""
        if ir is None:
            return None
        kind = ir[0]
        if kind == "typed":
            return ir[1], site.path, site.scope, site.tparams
        if kind == "call":
            return self._declared_call(ir, site)
        if kind == "name":
            return self._declared_name(ir[1], site)
        if kind == "field":
            base, _ = self.eval(ir[1], site)
            return self._declared_field(base, ir[2], site) if base is not None else None
        if kind == "lambda_param":
            return self._lambda_value(ir, site)
        return None

    def _lambda_value(self, ir: tuple, site: CallSite) -> _Declared | None:
        """A lambda parameter's type, from the call the lambda is passed to: ``carts.forEach(c -> ..)`` on a
        ``List<Cart>`` gives ``c`` a Cart, written where ``carts`` was declared."""
        call = ir[1]
        recv = self.declared(call[1], site) if call[1] not in (None, _UNKNOWN) else None
        text = lambda_param(recv[0], call[2], ir[2], ir[3]) if recv is not None else None
        return (text, *recv[1:]) if text is not None and recv is not None else None

    def _declared_call(self, call: tuple, site: CallSite) -> _Declared | None:
        """A call's value: the repository method's declared return, else a generic JDK method's (``_generic_value``)."""
        targets, _how = self.resolve_call(call[1], call[2], call[3], call[4], site)
        if not targets:
            return self._generic_value(call, site)
        m = targets[0]
        substituted = self._substituted_return(m, call[1], site)
        if substituted is not None:
            return substituted
        text = self._return_text(m, call[1], site)
        return (text, m.path, m.owner, m.tparams) if text is not None else None

    def _substituted_return(self, m: MethodInfo, recv: tuple | None, site: CallSite) -> _Declared | None:
        """A return type written with the method's class's type variables, seen through the receiver's type arguments:
        ``get()`` returning ``T`` on a ``Box<Cart>`` is a Cart, and ``List<T> all()`` a ``List<Cart>``, written where the
        receiver was declared. Only for a return that names one of those variables: any other return type resolves
        where the method was written."""
        found = self._receiver_arguments(m, recv, site)
        if found is None:
            return None
        bounds, declared = found
        names = set(_IDENT.findall(m.returns or ""))
        if not names & bounds.keys() or names & m.own_tparams or any(bounds.get(n, "") is None for n in names):
            return None  # no class variable, the method's own variable, or a wildcard with no upper bound
        return _IDENT.sub(lambda w: bounds.get(w.group()) or w.group(), m.returns or ""), *declared[1:]

    def _receiver_arguments(self, m: MethodInfo, recv: tuple | None, site: CallSite) -> tuple[dict[str, str | None], _Declared] | None:
        """The upper bound of each type variable of ``m``'s class, from the receiver's declared type arguments; None
        unless the receiver is declared as that class (a subclass that fixes the arguments is not followed)."""
        info = self.info(m.owner)
        declared = self.declared(recv, site) if info is not None and info.params and m.returns and recv not in (None, _UNKNOWN) else None
        if info is None or declared is None:
            return None
        _name, args = type_arguments(declared[0])
        if len(args) != len(info.params) or self.resolve_type(*declared) != m.owner:
            return None
        return dict(zip(info.params, map(upper_bound, args))), declared

    def _declared_name(self, name: str, site: CallSite) -> _Declared | None:
        """A field named bare: of the call's type, or of a type around it."""
        k = site.scope
        while k is not None:
            found = self._declared_field(k, name, site)
            if found is not None:
                return found
            k = self.outer_of(k)
        return None

    def _declared_field(self, key: TypeKey, name: str, site: CallSite) -> _Declared | None:
        found = self._field_decl(key, name, site)
        return (found[0], found[1].path, found[1].key, found[1].tparams) if found is not None else None

    def _generic_value(self, call: tuple, site: CallSite) -> _Declared | None:
        """The value of a call on a generic JDK type, from the receiver's type arguments: ``carts.get(0)`` on a
        ``List<Cart>`` is a Cart, written where ``carts`` was declared. The call itself stays unlinked."""
        recv = self.declared(call[1], site) if call[1] not in (None, _UNKNOWN) else None
        text = generic_return(recv[0], call[2], call[3]) if recv is not None else None
        return (text, *recv[1:]) if text is not None and recv is not None else None

    def _inside(self, key: TypeKey, scope: TypeKey | None) -> bool:
        """``scope`` is ``key`` or a type nested in it."""
        while scope is not None:
            if scope == key:
                return True
            scope = self.outer_of(scope)
        return False

    def eval(self, ir: tuple | None, site: CallSite) -> tuple[TypeKey | None, bool]:
        """(type the expression denotes, whether it names a type (a static receiver))."""
        if ir is None:
            return None, False
        kind = ir[0]
        if kind == "typed":
            return self.resolve_type(ir[1], site.path, site.scope, site.tparams), False
        if kind == "this":
            return site.scope, False
        if kind == "super":
            sup = self.supertypes(site.scope)
            return (sup[0] if sup else None), False
        if kind == "name":
            k = site.scope
            while k is not None:
                ft = self.field_type(k, ir[1], site)
                if ft is not None:
                    return ft, False
                if any(ir[1] in (self.info(h, site.path) or _NOINFO).fields for h in self._hierarchy(k)):
                    return None, False  # a field of a type the repository does not define
                k = self.outer_of(k)
            tk = self.resolve_type(ir[1], site.path, site.scope, site.tparams)
            return tk, tk is not None
        if kind == "qname":
            tk = self.resolve_type(ir[1], site.path, site.scope, site.tparams)
            if tk is not None:
                return tk, True
            head, *rest = ir[1].split(".")
            cur, _ = self.eval(("name", head), site)
            for f in rest:
                if cur is None:
                    return None, False
                nested = (cur[0], f"{cur[1]}.{f}")
                cur = nested if nested in self.types and f[:1].isupper() else self.field_type(cur, f, site)
            return cur, False
        if kind == "field":
            base, _ = self.eval(ir[1], site)
            return (self.field_type(base, ir[2], site) if base is not None else None), False
        if kind in ("call", "lambda_param"):
            value = self.declared(ir, site)
            return (self.resolve_type(*value) if value is not None else None), False
        return None, False

    def resolve_call(self, recv: tuple | None, name: str, arity: int, hints: tuple,
                     site: CallSite) -> tuple[list[MethodInfo], str]:
        """(targets, how): how is "bare", "static", "static_import", "receiver" or a reason it is not linked."""
        key = (recv, name, arity, hints, site.path, site.scope, site.anon)
        hit = self._calls.get(key)
        if hit is not None:
            return hit
        self._calls[key] = ([], "recursion")
        out = self._resolve_call(recv, name, arity, hints, site)
        self._calls[key] = out
        return out

    def _resolve_call(self, recv, name, arity, hints, site) -> tuple[list[MethodInfo], str]:
        if recv is None:
            for text in site.anon:
                ak = self.resolve_type(text, site.path, site.scope, site.tparams)
                if ak is not None:
                    found = self.lookup(ak, name, arity, hints, site)
                    if found:
                        return found, "bare"
            k = site.scope
            while k is not None:
                found = self.lookup(k, name, arity, hints, site)
                if found:
                    return found, "bare"
                k = self.outer_of(k)
            fs = self.files.get(site.path)
            owners = ([fs.static_single[name]] if fs and name in fs.static_single else []) + (fs.static_on_demand if fs else [])
            outside: list[TypeKey] = []
            for owner in owners:
                ok = self.resolve_type(owner, site.path, None)
                if ok is not None:
                    found = self.lookup(ok, name, arity, hints, site)
                    if found:
                        return found, "static_import"
                    outside.append(ok)
            for k in (*(self.resolve_type(text, site.path, site.scope, site.tparams) for text in site.anon), *self._around(site.scope)):
                if k is not None and self.named(k, name, site):  # the innermost that has one of the name (JLS 15.12.1)
                    if found := self._refused(k, name, arity, site):
                        return found, "bare"
                    break
                if k is None or not self._is_known(k, site):  # it may have one that no file of the project shows
                    break
            else:  # nor in a class around it: then what the imports bring, if all of them are of this project
                having = [k for k in outside if self.named(k, name, site)]
                if len(having) == 1 and len(outside) == len(owners) and (found := self._refused(having[0], name, arity, site)):
                    return found, "static_import"
            if owners:  # e.g. assertEquals from `import static org.junit.jupiter.api.Assertions.*`
                return [], "external_static_import"
            if name in OBJECT_METHODS:
                return [], "inherited_external"
            return [], "unresolved"
        if recv == _UNKNOWN:
            return [], "unknown_receiver"
        rk, static = self.eval(recv, site)
        if rk is None:
            return [], "external"
        found = self.lookup(rk, name, arity, hints, site)
        if found := found or self._refused(rk, name, arity, site):
            return found, "static" if static else "receiver"
        return [], "inherited_external" if self.info(rk) is not None else "external"

    def resolve_site(self, site: CallSite) -> tuple[list[MethodInfo], str]:
        if site.kind == "call":
            return self.resolve_call(site.recv, site.name, site.arity, site.hints, site)
        if site.kind == "ref":
            return self._resolve_reference(site)
        return self._resolve_constructor(site)

    def _resolve_constructor(self, site: CallSite) -> tuple[list[MethodInfo], str]:
        info = self.info(self._created_type(site), site.path)
        if info is None:
            return [], "external"
        if site.kind == "ref_new":  # `Type::new`: no arguments to choose by, so two constructors stay a tie
            return (list(info.ctors), "constructor") if info.ctors else ([], "implicit_constructor")
        cands = [m for m in info.ctors if _arity_ok(m, site.arity)]
        others = [m for m in info.ctors if site.kind != "this" or m.node_id != site.caller]  # `this(1)` never means the one that says it
        if not cands and len(others) == 1 and info.flavour != "record" and not self._hides_some(info):
            cands = others  # Java refuses the call
        if not cands:
            return [], "implicit_constructor"
        return self._pick(cands, site.hints, site), "anonymous_subclass" if site.kind == "anon" else "constructor"

    def _created_type(self, site: CallSite) -> TypeKey | None:
        """The type whose constructor a site runs: `this(..)` its own, `super(..)` its superclass's, else the named one."""
        if site.kind == "this":
            return site.scope
        if site.kind == "super":
            sup = self.supertypes(site.scope)
            return sup[0] if sup else None
        return self.resolve_type(site.name, site.path, site.scope, site.tparams)

    def _resolve_reference(self, site: CallSite) -> tuple[list[MethodInfo], str]:
        """`recv::m` (JLS 15.13.1): every method named ``m`` of the receiver's type. With no written arguments to
        choose by, overloads stay a tie (more than one target). `this::m` and `super::m` resolve as a bare call."""
        if site.recv == _UNKNOWN:
            return [], "unknown_receiver"
        rk, static = self.eval(site.recv, site)
        if rk is None:
            return [], "external"
        found = self.named(rk, site.name, site)
        if not found:
            return [], "inherited_external" if self.info(rk) is not None else "external"
        bare = site.recv is not None and site.recv[0] in ("this", "super")
        return found, "bare" if bare else "static" if static else "receiver"


class _NoInfo:
    fields: ClassVar[dict] = {}


_NOINFO = _NoInfo()


def _bound_of(p: str, m: MethodInfo) -> str:
    """A parameter typed by a type variable (``T``, ``T[]``) accepts what its erasure, the leftmost bound, accepts."""
    base = p.rstrip("[]")
    return erase(m.bounds.get(base, "Object")) + p[len(base):] if base in m.tparams else p


def _arity_ok(m: MethodInfo, arity: int) -> bool:
    return arity == m.arity or (m.varargs and arity >= m.arity - 1)


def _common_prefix(a: str, b: str) -> int:
    n = 0
    for x, y in zip(a.split("/"), b.split("/")):
        if x != y:
            break
        n += 1
    return n
