"""Kotlin: definitions from the syntax tree (L1: symbols with line spans).

Graph model: Java's id shapes (see ``java.py``), with Kotlin's declarations mapped onto them:
  Class / Interface / Enum  ``{path}:{Outer.Inner}:Class|Interface|Enum``   qualified ``{package}:{Outer.Inner}``
                            an ``object`` and a ``companion object`` are Classes (metadata object / companion; a
                            companion with no name is ``Companion``), an ``annotation class`` is an Interface
                            (metadata annotation_type); data, sealed, value and inner classes are Classes (modifiers)
  Function                  ``{path}:{name}:Function``: a top-level ``fun``. An extension names its receiver type,
                            ``{Receiver}.{name}`` (metadata receiver), as the Kotlin compiler's symbols do
  Method                    ``{path}:{Type}.{name}:Method``: a member ``fun``. Constructors are Methods named after
                            their class (metadata constructor): the primary constructor when the class header declares
                            one, and each ``constructor(..)``. A name declared more than once in one scope (overloads)
                            carries its erased parameter types, ``{Type}.{name}(Int,String)``, as in Java
  Constant                  ``{path}:{Type}.{NAME}:Constant``: a ``const val``; a read-only ``val`` with no getter of
                            its own at the top level, in an ``object`` or in a companion (what compiles to a static
                            final field); an enum entry (metadata enum_constant)
  DEFINES                   File -> top-level declaration -> its members and member types

Not symbols: a class's own properties (Java's instance fields), ``var``s, extension properties, type aliases, and any
declaration inside a function body, lambda, object expression or enum entry body (as a compiler exposes none of them).
Files whose header says "DO NOT EDIT" (generated code) are skipped.

Calls are not traced yet (L1). Every symbol carries ``calls_traced: False``, so dead-code analysis leaves Kotlin symbols
out instead of calling every function dead.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import Any, ClassVar

from code_intel.constants import EdgeType, NodeKind
from code_intel.models import Edge, Node
from pipeline.languages.base import BaseLanguagePlugin, RepoCtx
from pipeline.languages.engine import Grammar, LanguageSpec, text
from pipeline.languages.java import GENERATED, TEST_ANNOTATIONS, annotation_name, doc_comment, is_test_path
from pipeline.languages.java_calls import erase
from pipeline.source import read_source
from pipeline.symbol_names import DefinitionIds

SPEC = LanguageSpec(id="kotlin", extensions=frozenset({".kt"}), grammar_module="tree_sitter_kotlin", queries=())

_BODIES = frozenset({"class_body", "enum_class_body"})
# Layouts tree-sitter-kotlin 1.1.0 fails to parse, with the words to blank before parsing (the group named `w`), and
# the words in it to keep. Blanking keeps every byte offset and line, and loses only modifiers and annotations:
# - a primary constructor alone on the line after its class name with two or more modifiers or annotations before it
#   (`class ByteString` / `internal actual constructor(`); with one it parses. Its visibility is kept;
# - an annotation alone on the line before a property's accessor (`val size` / `@JvmName("size")` / `get() = ..`),
#   which the grammar fails on when the property has no declared type.
_GRAMMAR_TRAPS = (
    (
        re.compile(rb"\b(?:class|object)[ \t]+[^\n{(]*\n[ \t]*(?P<w>(?:@[\w.]+(?:\([^()\n]*\))?[ \t]+|\w+[ \t]+){2,})constructor\b"),
        re.compile(rb"\b(?:public|protected|internal|private)\b"),
    ),
    (re.compile(rb"^[ \t]*(?P<w>@[\w.:]+(?:\([^()\n]*\))?)[ \t]*\n[ \t]*(?:get|set)\b", re.MULTILINE), None),
)
_OBJECTS: dict[str, tuple[NodeKind, str]] = {
    "object_declaration": (NodeKind.CLASS, "object"),
    "companion_object": (NodeKind.CLASS, "companion"),
}
# what a class_declaration is, by its keyword or class modifier; anything else is a class
_CLASS_FLAVOURS: dict[str, tuple[NodeKind, str]] = {
    "interface": (NodeKind.INTERFACE, "interface"),
    "enum": (NodeKind.ENUM, "enum"),
    "annotation": (NodeKind.INTERFACE, "annotation_type"),
}
_TYPES = frozenset({"user_type", "nullable_type", "non_nullable_type", "parenthesized_type", "function_type"})
_VISIBILITIES = ("public", "protected", "internal", "private")
_TYPE_KINDS = frozenset({NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.ENUM})
_STAT_OF: dict[NodeKind, str] = {
    **dict.fromkeys(_TYPE_KINDS, "types"),
    NodeKind.FUNCTION: "functions",
    NodeKind.METHOD: "methods",
    NodeKind.CONSTANT: "constants",
}
_FLAGS = frozenset({"object", "companion", "annotation_type", "constructor", "enum_constant"})  # flavours kept as metadata


@dataclass
class _Def:
    kind: NodeKind
    flavour: str  # class, interface, enum, annotation_type, object, companion, function, method, constructor, ...
    decl: Any  # the declaration node (the primary_constructor node for a primary constructor)
    name: str
    name_node: Any
    owners: list  # enclosing type declarations, outermost first
    receiver: str = ""  # an extension's receiver type, simple name


@dataclass
class Facts:
    package: str
    defs: list[_Def]
    has_error: bool


def _mask_grammar_traps(source: bytes) -> bytes:
    """``source`` with the words of ``_GRAMMAR_TRAPS`` blanked to spaces."""
    out = bytearray(source)
    for trap, keep in _GRAMMAR_TRAPS:
        for m in trap.finditer(source):
            start, end = m.span("w")
            out[start:end] = b" " * (end - start)
            for k in keep.finditer(source, start, end) if keep is not None else ():
                out[k.start() : k.end()] = k.group()
    return bytes(out)


def _first(node, types) -> Any:
    return next((c for c in node.children if c.type in types), None)


def _descendants(node) -> Iterator[Any]:
    """Every node under ``node``, in source order."""
    for child in node.children:
        yield child
        yield from _descendants(child)


def _simple_type(node, source: bytes) -> str:
    """The class a type names, without package, type arguments or ``?``: ``a.b.Cart<T>?`` -> ``Cart``."""
    while node.type in ("nullable_type", "non_nullable_type", "parenthesized_type") and node.named_children:
        node = node.named_children[0]
    if node.type == "user_type":
        names = [c for c in node.children if c.type == "identifier"]
        return text(names[-1], source) if names else text(node, source)
    return "Function" if node.type == "function_type" else text(node, source)


def _receiver(decl, before, source: bytes) -> str:
    """An extension's receiver: the type written before the name (or before ``before``, a property's variable)."""
    for c in decl.children:
        if c == before:
            return ""
        if c.type in _TYPES:
            return _simple_type(c, source)
    return ""


def _modifiers(decl, source: bytes) -> tuple[list[str], list[str]]:
    """(modifier words, annotations as source text) of a declaration."""
    mods = _first(decl, ("modifiers",))
    if mods is None:
        return [], []
    words = [text(c, source) for c in mods.named_children if c.type != "annotation"]
    return words, [text(c, source) for c in mods.named_children if c.type == "annotation"]


def _name(node, source: bytes) -> str:
    """An identifier as the compiler names it, without the backticks that quote a name like ``-DeprecatedUtf8``."""
    return text(node, source).strip("`")


def _delegated_body(decl) -> Any:
    """The body of ``class C : I by d { .. }``, which tree-sitter-kotlin 1.1.0 reads as a call of ``d`` with a trailing
    lambda: that lambda. Kotlin reads the braces as the class body."""
    specifiers = _first(decl, ("delegation_specifiers",))
    last = specifiers.named_children[-1] if specifiers is not None and specifiers.named_children else None
    delegation = _first(last, ("explicit_delegation",)) if last is not None else None
    call = _first(delegation, ("call_expression",)) if delegation is not None else None
    lam = _first(call, ("annotated_lambda",)) if call is not None else None
    return _first(lam, ("lambda_literal",)) if lam is not None else None


def _type_name(decl, source: bytes) -> str:
    name = decl.child_by_field_name("name")
    return _name(name, source) if name is not None else "Companion"


def _parameters(decl) -> Any:
    return _first(decl, ("function_value_parameters", "class_parameters"))


def _type_kind(decl, source: bytes) -> tuple[NodeKind, str]:
    if decl.type in _OBJECTS:
        return _OBJECTS[decl.type]
    words = {c.type for c in decl.children if not c.is_named} | set(_modifiers(decl, source)[0])
    return next((_CLASS_FLAVOURS[w] for w in _CLASS_FLAVOURS if w in words), (NodeKind.CLASS, "class"))


def _is_constant(decl, owners: list, source: bytes) -> bool:
    """A property that compiles to a static final field: ``const val``, or a plain ``val`` outside a class."""
    words = _modifiers(decl, source)[0]
    if "const" in words:
        return True
    keyword = next((c.type for c in decl.children if c.type in ("val", "var")), "var")
    variable = _first(decl, ("variable_declaration",))
    plain = keyword == "val" and variable is not None and _first(decl, ("getter",)) is None
    static = not owners or owners[-1].type in _OBJECTS
    return plain and static and not _receiver(decl, variable, source)


def _param_types(params, source: bytes) -> list[str]:
    out, vararg = [], False
    for c in params.named_children if params is not None else ():
        if c.type == "parameter_modifiers":
            vararg = "vararg" in text(c, source)
        elif c.type in ("parameter", "class_parameter"):
            t = next((x for x in c.named_children if x.type in _TYPES), None)
            out.append(erase(_simple_type(t, source)) + ("..." if vararg else "") if t is not None else "?")
            vararg = False
    return out


class _Walker:
    """Collects the symbols of one file: a visitor per declaration node type, descending only through type bodies."""

    def __init__(self, source: bytes) -> None:
        self.source = source
        self.defs: list[_Def] = []

    def walk(self, container, owners: list) -> None:
        for child in container.named_children:
            visit = self._VISIT.get(child.type)
            if visit is not None:
                visit(self, child, owners)

    def _type(self, decl, owners: list) -> None:
        kind, flavour = _type_kind(decl, self.source)
        name_node = decl.child_by_field_name("name")
        name = _type_name(decl, self.source)
        self.defs.append(_Def(kind, flavour, decl, name, name_node or decl, owners))
        inner = [*owners, decl]
        primary = _first(decl, ("primary_constructor",))
        if primary is not None:
            self.defs.append(_Def(NodeKind.METHOD, "constructor", primary, name, name_node or decl, inner))
        body = _first(decl, _BODIES) or _delegated_body(decl)
        if body is not None:
            self.walk(body, inner)

    def _function(self, decl, owners: list) -> None:
        name_node = decl.child_by_field_name("name")
        if name_node is None:
            return
        kind, flavour = (NodeKind.METHOD, "method") if owners else (NodeKind.FUNCTION, "function")
        receiver = _receiver(decl, name_node, self.source)
        self.defs.append(_Def(kind, flavour, decl, _name(name_node, self.source), name_node, owners, receiver))

    def _constructor(self, decl, owners: list) -> None:
        if owners:
            self.defs.append(_Def(NodeKind.METHOD, "constructor", decl, _type_name(owners[-1], self.source), decl, owners))

    def _property(self, decl, owners: list) -> None:
        if _is_constant(decl, owners, self.source):
            name_node = _first(_first(decl, ("variable_declaration",)), ("identifier",))
            if name_node is not None:
                self.defs.append(_Def(NodeKind.CONSTANT, "constant", decl, _name(name_node, self.source), name_node, owners))

    def _annotated_expression(self, expr, owners: list) -> None:
        """tree-sitter-kotlin 1.1.0 reads an annotation class with annotations before it (``@Retention(..)
        annotation class Api``: nearly every annotation class) as an annotated expression over the bare words, with
        no syntax error. The words ``annotation class Name`` still declare it."""
        words = [n for n in _descendants(expr) if n.type == "identifier"]
        for keyword, cls, name in zip(words, words[1:], words[2:]):
            if text(keyword, self.source) == "annotation" and text(cls, self.source) == "class":
                self.defs.append(_Def(NodeKind.INTERFACE, "annotation_type", name, _name(name, self.source), name, owners))

    def _enum_entry(self, decl, owners: list) -> None:
        name_node = _first(decl, ("identifier",))
        if name_node is not None and owners:
            self.defs.append(_Def(NodeKind.CONSTANT, "enum_constant", decl, _name(name_node, self.source), name_node, owners))

    _VISIT: ClassVar[dict[str, Callable[[_Walker, Any, list], None]]] = {
        "class_declaration": _type,
        "object_declaration": _type,
        "companion_object": _type,
        "function_declaration": _function,
        "secondary_constructor": _constructor,
        "property_declaration": _property,
        "enum_entry": _enum_entry,
        "annotated_expression": _annotated_expression,
    }


def _saved_definitions(ctx: RepoCtx, files: list[Node]) -> dict[str, list[tuple[Node, Edge]]]:
    """Kotlin emits only file-local definitions. A bare file could have failed to read, so parse it again."""
    before, changed = ctx.before, ctx.changed
    if before is None or changed is None:
        return {}
    edited = {*changed.added, *changed.modified, *changed.removed}
    same = {f.file_path for f in files if f.file_path not in edited and before.get_node(f.id) is not None}
    saved: dict[str, list[tuple[Node, Edge]]] = {}
    for edge in before.iter_edges():
        if edge.type == EdgeType.DEFINES:
            node = before.get_node(edge.target_id)
            if node is not None and node.file_path in same and (node.metadata or {}).get("language") == "kotlin":
                saved.setdefault(node.file_path, []).append((node, edge))
    return saved


class KotlinPlugin(BaseLanguagePlugin):
    id = "kotlin"
    display_name = "Kotlin"
    extensions = SPEC.extensions
    shares_code_with = frozenset({"java"})
    maturity = "L1"
    grammar_module = SPEC.grammar_module
    import_statements = frozenset({"import"})

    def __init__(self) -> None:
        self._grammar = Grammar(SPEC)
        self.stats: Counter = Counter()

    def parse(self, graph, symtab, ctx):
        mount = ctx.mount
        files = [
            n
            for n in graph.iter_nodes()
            if n.kind == NodeKind.FILE and n.file_path.startswith(mount) and self.owns(n.file_path[len(mount) :])
        ]
        ctx.log(f"Parsing {len(files)} Kotlin files...")
        self.stats = Counter()
        saved = _saved_definitions(ctx, files)
        for fnode in sorted(files, key=lambda n: n.file_path):
            if definitions := saved.get(fnode.file_path):
                for node, edge in definitions:
                    graph.add_node(node)
                    graph.add_edge(edge)
                    symtab.add(node)
                continue
            try:
                source = self._parseable(read_source(ctx.root / fnode.file_path[len(mount) :]).replace(b"\x00", b" "))
            except OSError:
                self.stats["unreadable"] += 1
                continue
            if GENERATED.search(source[:2048].decode("utf-8", errors="replace")):
                self.stats["generated"] += 1
                continue
            self._add_file(graph, symtab, fnode, source)
        s = self.stats
        if saved:
            ctx.log(f"Reused definitions from {len(saved)} Kotlin files")
        ctx.log(
            f"Parsed {s['files']} Kotlin files ({s['files_with_errors']} with syntax errors, {s['generated']} generated "
            f"skipped): {s['types']} types, {s['functions']} functions, {s['methods']} methods, {s['constants']} constants"
        )
        return graph

    def _parseable(self, raw: bytes) -> bytes:
        """``raw`` with ``_GRAMMAR_TRAPS`` masked, when that makes it parse without an error; else ``raw``. Where an
        error remains, masking only moves the damage: okio's ByteString.kt then parsed past the constructor, and the
        rest of its class floated out as 39 top-level functions, wrong where the unmasked parse only missed them."""
        masked = _mask_grammar_traps(raw)
        return masked if masked != raw and not self._grammar.parse(masked).root_node.has_error else raw

    def extract(self, source: bytes) -> Facts:
        """Package, definitions in source order and whether the tree has syntax errors, for one file."""
        root = self._grammar.parse(source).root_node
        header = _first(root, ("package_header",))
        name = _first(header, ("qualified_identifier", "identifier")) if header is not None else None
        walker = _Walker(source)
        walker.walk(root, [])
        defs = sorted(walker.defs, key=lambda d: (d.name_node.start_byte, d.decl.start_byte))
        return Facts("".join(text(name, source).split()) if name is not None else "", defs, root.has_error)

    def _add_file(self, graph, symtab, fnode: Node, source: bytes) -> None:
        facts = self.extract(source)
        self.stats["files"] += 1
        self.stats["files_with_errors"] += int(facts.has_error)
        ids = _Ids(fnode.file_path, facts, source)
        for d in facts.defs:
            node = self._node(d, ids, fnode, source)
            graph.add_node(node)
            graph.add_edge(Edge(source_id=ids.of_type(d.owners) if d.owners else fnode.id, target_id=node.id, type=EdgeType.DEFINES))
            symtab.add(node)

    def _node(self, d: _Def, ids: _Ids, fnode: Node, source: bytes) -> Node:
        words, annotations = _modifiers(d.decl, source)
        self.stats[_STAT_OF[d.kind]] += 1
        params = _parameters(d.decl) if d.kind != NodeKind.CONSTANT else None
        node_id, local = ids.of(d)
        return Node(
            id=node_id,
            name=d.name,
            kind=d.kind,
            file_path=fnode.file_path,
            start_line=d.decl.start_point[0] + 1,
            end_line=d.decl.end_point[0] + 1,
            docstring=doc_comment(d.decl, source),
            qualified_name=f"{ids.package}:{local}" if ids.package else local,
            decorators=annotations or None,
            is_test=ids.test or any(annotation_name(a) in TEST_ANNOTATIONS for a in annotations),
            parameters=text(params, source) if params is not None else None,
            source=_header(d.decl, source) if d.kind in _TYPE_KINDS else text(d.decl, source)[:4000],
            metadata=_meta(d, words),
        )


def _meta(d: _Def, words: list[str]) -> dict[str, Any]:
    visibility = next((w for w in _VISIBILITIES if w in words), "public")  # Kotlin's default is public
    meta: dict[str, Any] = {
        "language": "kotlin",
        "calls_traced": False,
        "dead_code_roots": False,
        "visibility": visibility,
        "exported": visibility in ("public", "protected"),
        "name_line": d.name_node.start_point[0] + 1,
    }
    meta.update({k: v for k, v in (("modifiers", words), ("receiver", d.receiver)) if v})
    meta.update(dict.fromkeys(_FLAGS & {d.flavour}, True))
    if d.decl.type == "primary_constructor":
        meta["primary"] = True
    return meta


def _header(decl, source: bytes) -> str:
    """A type's declaration up to its body: modifiers, name, type parameters, constructor, supertypes."""
    body = _first(decl, _BODIES)
    end = body.start_byte if body is not None else decl.end_byte
    return source[decl.start_byte : end].decode("utf-8", errors="replace").strip()[:4000]


@dataclass
class _Ids:
    """Node ids and local names for one file's definitions: owners' names, overload keys, repeats kept apart."""

    path: str
    facts: Facts
    source: bytes

    def __post_init__(self) -> None:
        self.ids = DefinitionIds(self.path)
        self.package = self.facts.package
        self.test = is_test_path(self.path)
        self.overloads = Counter(self._scope(d) for d in self.facts.defs if d.kind in (NodeKind.FUNCTION, NodeKind.METHOD))

    def _scope(self, d: _Def) -> tuple[int, str]:
        return (d.owners[-1].start_byte if d.owners else -1, f"{d.receiver}.{d.name}")

    def _owner_path(self, owners: list) -> list[str]:
        return [_type_name(o, self.source) for o in owners]

    def of_type(self, owners: list) -> str:
        """The id of the innermost owner, a type declared earlier in this file."""
        kind = _type_kind(owners[-1], self.source)[0]
        return f"{self.path}:{'.'.join(self._owner_path(owners))}:{kind}"

    def of(self, d: _Def) -> tuple[str, str]:
        """The node ID and local name, including the overload key and any repeat number."""
        member = f"{d.receiver}.{d.name}" if d.receiver else d.name
        if d.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and self.overloads[self._scope(d)] > 1:
            member += f"({','.join(_param_types(_parameters(d.decl), self.source))})"
        local = ".".join([*self._owner_path(d.owners), member])
        return self.ids.add(local, d.kind)
