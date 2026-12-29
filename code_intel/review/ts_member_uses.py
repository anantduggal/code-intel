"""Recheck TypeScript member uses whose base-graph target disappeared."""

from __future__ import annotations

import re
from collections import Counter, defaultdict, deque
from collections.abc import Callable, Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from functools import cached_property, lru_cache, partial
from typing import TYPE_CHECKING, NamedTuple

from tree_sitter import Language, Node, Query

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import places_of
from code_intel.review.call_fits import minimum_arguments
from code_intel.review.model import Evidence, Finding
from code_intel.review.sources import WORKTREE, Snapshot, SnapshotFiles
from code_intel.review.ts_declarations import Declarations
from code_intel.review.ts_narrowing import ReceiverChecks, _FilteredItem
from code_intel.review.ts_types import _is_optional
from code_intel.review.word_search import lines_with
from pipeline.frameworks.tsast import string_value
from pipeline.languages.ts_builtins import OBJECT_MEMBERS
from pipeline.languages.ts_calls import (
    _FUNCTIONS,
    _LITERAL_TYPES,
    _TAKEN_NAMES,
    ClassInfo,
    Module,
    TsCallTracer,
    _asks_for_no_more,
    _at,
    _cast_type,
    _Ends,
    _fixed_text,
    _InCall,
    _is_required,
    _is_rest,
    _is_static,
    _keys_of,
    _known,
    _member_name,
    _On,
    _options,
    _overloads,
    _parameter_type,
    _parameters,
    _taken,
    _text,
    _Type,
    _type_parameter,
    _type_parameters_in,
    _types_declared_in,
    _Walker,
    names_from_react,
)
from pipeline.languages.ts_field_uses import FieldUses
from pipeline.syntax_search import captures
from pipeline.ts_parser import _class_namespace, parse_file, unwrap_expression
from pipeline.ts_scopes import member_key

if TYPE_CHECKING:
    from code_intel.models import Node as GraphNode
    from code_intel.review.checks import Context, Index
    from code_intel.review.linemap import FileDiff
    from pipeline.ts_flow import Flow, Held

_TYPES = frozenset({NodeKind.CLASS, NodeKind.INTERFACE, NodeKind.TYPE_ALIAS})
_LINKS = frozenset({EdgeType.READS, EdgeType.WRITES, EdgeType.CALLS, EdgeType.REFERENCES})
_SUPPRESSED = re.compile(r"^\s*(?://|/\*+|\*)\s*@ts-(?:ignore|expect-error)\b")
_CASTS = frozenset({"as_expression", "satisfies_expression", "type_assertion"})
_WRAPPED = frozenset({"parenthesized_expression", "non_null_expression"})
_NOCHECK = re.compile(r"^\s*(?://|/\*+)\s*@ts-nocheck\b")
_DECLARATION = re.compile(rb"\b(?:class|interface|type|enum)\b")


class _ReturnedType(NamedTuple):
    required: frozenset[str]
    missing: frozenset[str]
    weak_mismatch: bool


class MemberType(NamedTuple):
    owner: str | None
    bases: frozenset[str]
    has: bool | None
    supplied_by: frozenset[str]
    narrowed: bool = False
    returned: _ReturnedType | None = None


MemberObserver = Callable[[str, int, int | None, str, list[MemberType] | None, bool], None]
TypeValue = tuple | None


def _owner(tracer: TsCallTracer, info: ClassInfo) -> str | None:
    if info.node_id is not None:
        return info.node_id
    declaration = info.declaration
    if declaration is None:
        return None
    kind = NodeKind.INTERFACE if declaration.type == "interface_declaration" else NodeKind.TYPE_ALIAS
    key = f"{info.module.path}:{info.name}:{kind}"
    return key if tracer.graph.get_node(key) is not None else None


def _asserts_any(node: Node) -> bool:
    while node.type in _WRAPPED and node.named_children:
        node = node.named_children[0]
    if node.type == "as_expression":
        return _text(node.named_children[-1]) == "any"
    if node.type == "type_assertion":
        return _text(next(iter(node.named_children[0].named_children), None)) == "any"
    return False


def _module_is_checked(module: Module) -> bool:
    if not module.typed:
        return False
    for child in module.tree.root_node.named_children:
        if child.type not in ("comment", "hash_bang_line"):
            break
        if _NOCHECK.match(_text(child)):
            return False
    return True


def _cast_at(node: Node) -> bool:
    while node.type in _WRAPPED and node.named_children:
        node = node.named_children[0]
    return node.type in _CASTS


def _cast_around(node: Node) -> bool:
    parent = node.parent
    while parent is not None and parent.type in _WRAPPED | {"pair", "object", "array", "spread_element"}:
        parent = parent.parent
    return parent is not None and parent.type in _CASTS


def _inferred_return(literal: Node) -> bool:
    """The literal flows into a function's inferred return, without a direct annotation check."""
    node = literal
    parent = node.parent
    while parent is not None and parent.type in (_WRAPPED | {"pair", "object", "array", "ternary_expression", "spread_element"}):
        if parent.type == "ternary_expression" and parent.child_by_field_name("condition") == node:
            return False
        node, parent = parent, parent.parent
    if parent is None:
        return False
    if parent.type == "return_statement":
        while parent is not None and parent.type not in _FUNCTIONS:
            parent = parent.parent
    elif parent.type != "arrow_function" or parent.child_by_field_name("body") != node:
        return False
    return parent is not None and parent.child_by_field_name("return_type") is None


def _known_literal_keys(literal: Node) -> frozenset[str] | None:
    """Include literal spreads. An unread spread or key can supply any required member."""
    keys: set[str] = set()
    pending = [literal]
    while pending:
        obj = pending.pop()
        keys.update(_keys_of(obj))
        for part in obj.named_children:
            if part.type == "spread_element":
                value = next((child for child in part.named_children if child.type != "comment"), None)
                while value is not None and value.type in _WRAPPED:
                    value = next((child for child in value.named_children if child.type != "comment"), None)
                if value is None or value.type != "object":
                    return None
                pending.append(value)
            else:
                key = part.child_by_field_name("key") or part.child_by_field_name("name") or part
                if key.type == "computed_property_name":
                    return None
    return frozenset(keys)


@lru_cache(maxsize=2)
def _guard_queries(language: Language) -> Query:
    return Query(
        language,
        """
        (type_predicate type: (_) @predicate_type)
    """,
    )


@lru_cache(maxsize=2)
def _declaration_queries(language: Language) -> Query:
    return Query(
        language,
        """
        (class_declaration name: (_) @name)
        (abstract_class_declaration name: (_) @name)
        (class name: (_) @name)
        (interface_declaration name: (_) @name)
        (type_alias_declaration name: (_) @name)
        (enum_declaration name: (_) @name)
    """,
    )


def _competing_names(head: Snapshot, wanted: set[str], reads: Callable[[str], bool]) -> set[str]:
    """Count declarations even when the head graph omitted them, as it does for module augmentations."""
    folder, ref = head.where_git_looks
    paths = {path for path, _, _ in lines_with(folder, ref, wanted)}
    counts: Counter[str] = Counter()
    for path in sorted(paths):
        if not reads(path):
            continue
        source = head.source(path)
        if _DECLARATION.search(source):
            tree = parse_file(path, source).tree
            counts.update(
                name
                for node in captures(_declaration_queries(tree.language), tree.root_node).get("name", ())
                if (name := _text(node)) in wanted
            )
    return {name for name, count in counts.items() if count > 1}


class _MemberFields(FieldUses):
    """Use the existing JSX prop types where the ordinary walker obtains them."""

    def __init__(self, walker: _MemberWalker) -> None:
        super().__init__(walker)
        self.member_walker = walker

    def properties(self, tag: Node, types: list[TypeValue]) -> None:
        for part in tag.named_children:
            if part.type == "jsx_attribute" and part.named_children:
                key = part.named_children[0]
                if key.type == "property_identifier":
                    self.member_walker.inspect(key, key, member_key(key), lambda: types, contextual=True)


class _MemberTracer(TsCallTracer):
    def __init__(self, snapshot: Snapshot, type_sources: Callable[[], set[str]]) -> None:
        self.declarations = Declarations(snapshot)
        self._snapshot_files = _source_files(snapshot)
        super().__init__(
            snapshot.graph,
            snapshot.root,
            real_paths=True,
            repository=self._snapshot_files,
            source=self._read_source,
        )
        self.type_sources = type_sources

    def _read_source(self, name: str) -> bytes | None:
        if name in self.declarations.sources:
            return self.declarations.sources[name]
        if self._snapshot_files is not None:
            return self._snapshot_files.source(name)
        return self.declarations.side.source(name) or None

    def target(self, m: Module, spec: str, loaded_by: str | None = None) -> Module | None:
        key = m.path, spec, loaded_by
        if key not in self._targets and super().target(m, spec, loaded_by) is None:
            path = self.declarations.resolve(self.resolver, m.path, spec)
            if path is not None:
                self._targets[key] = self.module(path)
        return self._targets[key]

    def _bound_by(self, m: Module, name: str) -> tuple | None:
        bound = super()._bound_by(m, name)
        if bound is None and name not in m.imports and name in m.functions:
            return ("local", m, name)  # An ambient signature may have no graph node.
        return bound

    @cached_property
    def _project_type_nodes(self) -> dict[str, GraphNode]:
        return {node.id: node for nodes in self.nodes_by_file.values() for node in nodes if node.kind in _TYPES}

    def _project_type(self, type_id: str) -> ClassInfo | None:
        node = self._project_type_nodes.get(type_id)
        if node is None or (module := self.module(node.file_path)) is None:
            return None
        info = module.classes.get(node.name) or self.class_of(type_id)
        return info if info is not None and _owner(self, info) == type_id else None

    @cached_property
    def project_types(self) -> dict[str, ClassInfo]:
        return {type_id: info for type_id in self._project_type_nodes if (info := self._project_type(type_id)) is not None}

    @cached_property
    def _linked_subtypes(self) -> dict[str, list[str]]:
        derived: dict[str, list[str]] = defaultdict(list)
        for kind in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS):
            for edge in self.graph.get_edges(kind):
                if edge.source_id in self._project_type_nodes and edge.target_id in self._project_type_nodes:
                    derived[edge.target_id].append(edge.source_id)
        return derived

    @cached_property
    def derived_types(self) -> dict[str, set[str]]:
        return {
            type_id: {child for child in children if child in self.project_types}
            for type_id, children in self._linked_subtypes.items()
            if type_id in self.project_types
        }

    @cached_property
    def additional_types(self) -> set[ClassInfo]:
        """Types declared in source but absent from the graph, including types written inside predicates."""
        inferred: set[ClassInfo] = set()
        for path in sorted(self.type_sources()):
            if (module := self.module(path)) is None:
                continue
            inferred.update(module.classes.values())
            types = captures(_guard_queries(module.tree.language), module.tree.root_node).get("predicate_type", ())
            inferred.update(
                option[1] for node in types for option in _options(self.ty_from_annotation(module, node)) if option[0] == "class"
            )
        return inferred

    def subtype_may_supply(self, owner: ClassInfo, side: str, member: str) -> bool:
        """A subtype can still provide the member even when the base no longer declares it."""
        base = owner.whose or owner
        return bool(self.worked_out((base, side, member, "member on a subtype"), lambda: self._subtype_may_supply(base, side, member)))

    def _subtype_may_supply(self, base: ClassInfo, side: str, member: str) -> bool:
        base_id = _owner(self, base)
        if base_id is not None and self._linked_subtype_may_supply(base_id, side, member):
            return True
        known = {base_id} if base_id is not None else set()
        todo = list(self.derived_types.get(base_id, ())) if base_id is not None else []
        while todo:
            type_id = todo.pop()
            if type_id not in known:
                known.add(type_id)
                todo.extend(self.derived_types.get(type_id, ()))
        bases = [base, *(self.project_types[key] for key in known if key != base_id)]
        return any(
            other is not base
            and self.has_member(other.side(side), member) is not False
            and (type_id in known or any(self.is_one(other, parent) for parent in bases))
            for type_id, other in self.project_types.items()
        ) or any(
            other is not base
            and self.has_member(other.side(side), member) is not False
            and any(self.is_one(other, parent) or self._declares_implementation(other, parent) for parent in bases)
            for other in self.additional_types
        )

    def _linked_subtype_may_supply(self, base_id: str, side: str, member: str) -> bool:
        """Look at the nearest linked types before considering the rest of the project."""
        children = self._linked_subtypes.get(base_id)
        if not children or self._project_type(base_id) is None:
            return False
        seen = {base_id}
        pending = deque(children)
        while pending:
            type_id = pending.popleft()
            if type_id in seen:
                continue
            seen.add(type_id)
            if (info := self._project_type(type_id)) is None:
                continue
            if self.has_member(info.side(side), member) is not False:
                return True
            pending.extend(self._linked_subtypes.get(type_id, ()))
        return False

    def _declares_implementation(self, other: ClassInfo, parent: ClassInfo) -> bool:
        """A source-only declaration has no IMPLEMENTS edge in the graph."""
        declaration = other.declaration
        if declaration is None:
            return False
        return any(
            option[0] == "class" and self.is_one(option[1], parent)
            for heritage in declaration.named_children
            if heritage.type == "class_heritage"
            for clause in heritage.named_children
            if clause.type == "implements_clause"
            for ty in clause.named_children
            for option in _options(self.ty_from_annotation(other.module, ty))
        )

    def _index_declaration(self, module: Module, declaration: Node) -> list[str]:
        """Let the existing function lookup see predicates declared without implementations."""
        if declaration.type == "ambient_declaration":
            for child in declaration.named_children:
                if child.type in (
                    "lexical_declaration",
                    "variable_declaration",
                    "function_signature",
                    "class_declaration",
                    "abstract_class_declaration",
                    "interface_declaration",
                    "type_alias_declaration",
                ):
                    names = super()._index_declaration(module, child)
                    name = child.child_by_field_name("name")
                    return names or ([_text(name)] if name is not None else [])
        return super()._index_declaration(module, declaration)


class _MemberWalker(_Walker):
    """Observe removed names using the public graph builder's existing receiver inference."""

    def __init__(
        self,
        tracer: TsCallTracer,
        module: Module,
        cls: ClassInfo | None = None,
        called_on: _On | None = None,
    ) -> None:
        super().__init__(tracer, module, cls, called_on)
        self.observer: MemberObserver | None = None
        self.receiver_checks: ReceiverChecks | None = None

    def held(self, flow: Flow, values: frozenset[Held]) -> TypeValue:
        value = super().held(flow, values)
        if (
            value is not None
            and value[0] == "elem"
            and any(held.how == "set" for held in values)
            and all(declaration.child_by_field_name("type") is None for declaration in flow.declarations)
        ):
            initial = self.first_type(flow)
            if initial is not None and initial[0] == "elem":
                # TypeScript keeps a non-union array's inferred type on a later assignment.
                return initial
        return value

    def returned_by_member(self, ot: TypeValue, prop: str, args: list[Node], read: _InCall | None = None) -> TypeValue:
        if ot is not None and ot[0] == "elem" and prop == "filter" and args and self.receiver_checks is not None:
            return ("elem", self.receiver_checks.filtered(args[0], ot[1], lambda info: _public_members(self.tr, info).names))
        return super().returned_by_member(ot, prop, args, read)

    def observe(
        self,
        wanted: Mapping[str, Mapping[str, ClassInfo]],
        sites: Collection[tuple[int, int | None, str]],
        observer: MemberObserver,
        narrow: bool,
    ) -> None:
        self.fields = _MemberFields(self)
        self.wanted, self.sites, self.observer, self.narrow = wanted, set(sites), observer, narrow
        self.checked_file = _module_is_checked(self.m)
        self.receiver_checks = ReceiverChecks(self) if self.checked_file else None
        self.run()

    def link_bases(self, declaration: Node, info: ClassInfo | None, node_id: str | None = None) -> None:
        """The graph already contains the declaration links."""

    def inspect(
        self,
        site: Node,
        key: Node,
        name: str,
        read: Callable[[], list[TypeValue]],
        *,
        contextual: bool = False,
        receiver: Node | None = None,
        literal: Node | None = None,
    ) -> None:
        if self.observer is None or name not in self.wanted:
            return
        line, column = _at((self.lines, self.written_at(key)))
        sites = {(line, column), (line, None), (self.line_of(site), None)}
        matched = [(row, col) for row, col in sorted(sites, key=lambda at: (at[0], at[1] or -1)) if (row, col, name) in self.sites]
        if not matched:
            return
        allowed = receiver is not None and _asserts_any(receiver)
        refined = (
            self.receiver_checks.at(receiver, name) if receiver is not None and self.receiver_checks is not None and not allowed else None
        )
        structural = literal is not None and _inferred_return(literal)
        keys = _known_literal_keys(literal) if literal is not None and structural else None
        answers = (
            None
            if allowed
            else self.member_types(
                name,
                [refined.type] if refined is not None else read(),
                contextual,
                refined.checked if refined is not None else False,
                keys,
            )
        )
        proven_site = (
            self.narrow
            and self.checked_file
            and (literal is None or not _cast_around(literal))
            and (receiver is None or not _cast_at(receiver))
            and (
                not structural
                or (
                    bool(answers)
                    and all(answer.returned and (answer.returned.missing or answer.returned.weak_mismatch) for answer in answers)
                )
            )
        )
        for row in {row for row, _ in matched}:
            self.observer(self.m.path, row, column if row == line else None, name, answers, proven_site)

    def member_types(
        self, name: str, types: list[TypeValue], contextual: bool, narrowed: bool, keys: frozenset[str] | None
    ) -> list[MemberType]:
        answers = []
        for ty in types:
            for option in _options(ty):
                side = option[0]
                if side not in ("class", "static"):
                    answers.append(MemberType(None, frozenset(), None, frozenset()))
                    continue
                info = option[1].side(side)
                owner = _owner(self.tr, info)
                bases = frozenset(key for key, parent in self.wanted[name].items() if key != owner and self.tr.is_one(info, parent))
                supplied = (
                    frozenset(key for way in self.tr._ways(info, name) or () if (key := _owner(self.tr, way[-1])) is not None)
                    if not self.narrow
                    else frozenset()
                )
                empty = contextual and info.shape and not (info.parts or info.fields or info.functions or info.entries is not None)
                has = True if info.declares(name) or empty else self.tr.has_member(info, name)
                if (
                    self.narrow
                    and has is False
                    and (
                        self.tr._ways(info, name) != []
                        or (isinstance(option, _FilteredItem) and owner is None and bool(bases))
                        or (
                            not narrowed
                            and owner in self.wanted[name]
                            and isinstance(self.tr, _MemberTracer)
                            and self.tr.subtype_may_supply(info, side, name)
                        )
                    )
                ):
                    has = None
                returned = _returned_type(self.tr, info, keys) if keys is not None else None
                answers.append(MemberType(owner, bases, has, supplied, narrowed, returned))
        return answers

    def used_member(self, node: Node) -> None:
        if (taken := _taken(node)) is not None:
            receiver, name = taken
            key = node.child_by_field_name("property") or node.child_by_field_name("index")
            if key is not None and receiver is not None:
                self.inspect(node, key, name, lambda: [self.infer_operand(receiver, 0)], receiver=receiver)
        super().used_member(node)

    def taken_apart(self, pattern: Node) -> None:
        for part in pattern.named_children:
            key = part.child_by_field_name("key") or part.child_by_field_name("left") or part
            name = _text(key) if key.type in _TAKEN_NAMES else _fixed_text(key)
            if name is not None:
                self.inspect(key, key, name, lambda: [self.of_pattern(pattern)])
        super().taken_apart(pattern)

    def visit(self, node: Node) -> Iterator[Node]:
        if node.type == "object":
            for part in node.named_children:
                key = part.child_by_field_name("key") if part.type == "pair" else part
                if key is not None and key.type in ("property_identifier", "string", "shorthand_property_identifier"):
                    self.inspect(key, key, member_key(key), lambda: self.said_of(node), contextual=True, literal=node)
        yield from super().visit(node)


def _source_files(snapshot: Snapshot) -> SnapshotFiles | None:
    return SnapshotFiles(snapshot) if snapshot.repo is not None and snapshot.sha != WORKTREE else None


class MemberRecheck:
    """Lazy lookup of each side, shared by the use and declaration checks."""

    def __init__(self, ctx: Context) -> None:
        self.ctx = ctx

    @cached_property
    def base(self) -> TsCallTracer:
        return _MemberTracer(self.ctx.base, set)

    @cached_property
    def head(self) -> TsCallTracer:
        return _MemberTracer(self.ctx.head, lambda: _additional_type_sources(self.ctx))


@contextmanager
def member_recheck(ctx: Context) -> Iterator[MemberRecheck]:
    read = MemberRecheck(ctx)
    try:
        yield read
    finally:
        if "base" in vars(read) or "head" in vars(read):
            TsCallTracer.is_shadowed.cache_clear()
            for cache in (_parameters, _type_parameter, _type_parameters_in, _types_declared_in, names_from_react):
                cache.cache_clear()


def observe_members(
    tracer: TsCallTracer,
    wanted: Mapping[str, Mapping[str, set[str]]],
    observer: MemberObserver,
    *,
    sites: Mapping[str, Collection[tuple[int, int | None, str]]],
    narrow: bool = True,
) -> None:
    for path, names in sorted(wanted.items()):
        owners: dict[str, dict[str, ClassInfo]] = {name: {} for name in names}
        for name, ids in names.items():
            for id_ in ids:
                if (node := tracer.graph.get_node(id_)) is not None and (module := tracer.module(node.file_path)) is not None:
                    if (info := module.classes.get(node.name) or tracer.class_of(id_)) is not None:
                        owners[name][id_] = info
        if (module := tracer.module(path)) is not None:
            _MemberWalker(tracer, module).observe(owners, sites[path], observer, narrow)


def _snapshots_available(ctx: Context) -> bool:
    return all(snap.root.is_dir() or (snap.repo is not None and snap.root.parent.is_dir()) for snap in (ctx.base, ctx.head))


def _class_paths(index: Index, owner: str, aliases: Mapping[str, set[str]]) -> dict[str, set[str | None]]:
    """Derived classes and their directly implemented types on the path to this contract."""
    seen: set[tuple[str, str | None]] = {(owner, None)}
    pending: list[tuple[str, str | None]] = [(owner, None)]
    classes: dict[str, set[str | None]] = defaultdict(set)
    while pending:
        current, contract = pending.pop()
        for alias in aliases.get(current, ()):
            state = alias, contract
            if state not in seen:
                seen.add(state)
                pending.append(state)
        for edge in index.incoming.get(current, ()):
            if edge.type not in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS) or (edge.metadata or {}).get("by_shape"):
                continue
            target = index.nodes.get(edge.source_id)
            if target is None or target.kind not in _TYPES:
                continue
            state = (target.id, current if edge.type == EdgeType.IMPLEMENTS else contract)
            if state not in seen:
                seen.add(state)
                if target.kind == NodeKind.CLASS:
                    classes[target.id].add(state[1])
                if state[1] is None or target.kind != NodeKind.CLASS:
                    pending.append(state)
    return classes


def _heritage_aliases(index: Index) -> set[str]:
    return {
        node.id
        for node in index.symbols.values()
        if node.kind == NodeKind.TYPE_ALIAS
        and any(edge.type in (EdgeType.EXTENDS, EdgeType.IMPLEMENTS) for edge in index.incoming.get(node.id, ()))
    }


def _contract_aliases(tracer: TsCallTracer, index: Index, aliases: set[str]) -> dict[str, set[str]]:
    """Find the named contracts reached through aliases used in written heritage."""
    links: dict[str, set[str]] = defaultdict(set)
    for alias in sorted(aliases):
        node = index.nodes[alias]
        module = tracer.module(node.file_path)
        value = module.types.get(node.name) if module is not None else None
        if module is None or value is None:
            continue
        pending: list[_Type] = [(module, value, None)]
        intersections: set[tuple[str, int]] = set()
        while pending:
            ends = _Ends(tracer, pending, apart=True, left=_MEMBER_MAPPERS)
            pending = []
            for (at, part, given), is_open in zip(ends.found, ends.is_open, strict=True):
                if part is None or is_open:
                    continue
                if part.type == "intersection_type":
                    place = at.path, part.id
                    if place not in intersections:
                        intersections.add(place)
                        pending.extend((at, child, given) for child in part.named_children if child.type != "comment")
                    continue
                ty = tracer._ty_of([(at, part, given)])
                if ty is not None and ty[0] == "class" and (owner := _owner(tracer, ty[1])) is not None:
                    links[owner].add(alias)
    return links


def _written_implements(cls: ClassInfo) -> Iterator[Node]:
    if cls.declaration is not None:
        for heritage in cls.declaration.named_children:
            if heritage.type == "class_heritage":
                for clause in heritage.named_children:
                    if clause.type == "implements_clause":
                        yield from clause.named_children


def _contract_files(index: Index, owner: GraphNode) -> set[str]:
    """Follow imports of the interface or its declaring module, through re-export files."""
    paths = {owner.file_path}
    pending = [owner.id, f"{owner.file_path}:{owner.file_path.rpartition('/')[2]}:{NodeKind.FILE}"]
    seen = set(pending)
    while pending:
        for edge in index.incoming.get(pending.pop(), ()):
            if edge.type not in (EdgeType.IMPORTS, EdgeType.USES_TYPE):
                continue
            source = index.nodes.get(edge.source_id)
            if source is None or source.kind != NodeKind.FILE:
                continue
            paths.add(source.file_path)
            if (edge.metadata or {}).get("reexport") and source.id not in seen:
                seen.add(source.id)
                pending.append(source.id)
    return paths


def _required_owners(tracer: TsCallTracer, written: _Type) -> Iterator[str]:
    """Resolve the exact types that reach a library Required in written heritage."""
    pending = [(written, False)]
    seen: set[tuple[str, int, bool]] = set()
    while pending:
        term, required = pending.pop()
        ends = _Ends(tracer, [term], apart=True, left=_MEMBER_MAPPERS)
        for (module, part, given), is_open in zip(ends.found, ends.is_open, strict=True):
            if part is None or is_open:
                continue
            place = module.path, part.id, required
            if place in seen:
                continue
            seen.add(place)
            if part.type == "intersection_type":
                pending.extend(((module, child, given), required) for child in part.named_children if child.type != "comment")
                continue
            mapper, args = tracer.library_type(module, part) if part.type == "generic_type" else ("", [])
            if mapper in _MEMBER_MAPPERS and args:
                pending.append(((module, args[0], given), required or mapper == "Required"))
            elif required:
                ty = tracer._ty_of([(module, part, given)])
                if ty is not None and ty[0] == "class" and (owner := _owner(tracer, ty[1])) is not None:
                    yield owner


def _required_paths(tracer: TsCallTracer, index: Index, owners: Collection[str]) -> dict[str, dict[str, dict[int, Node]]]:
    """Classes with mapped clauses, kept as source declarations rather than graph edges."""
    candidates: dict[str, set[str]] = defaultdict(set)
    paths: dict[str, dict[str, dict[int, Node]]] = {owner: {} for owner in owners}
    for owner in owners:
        node = index.nodes[owner]
        if node.kind in (NodeKind.INTERFACE, NodeKind.TYPE_ALIAS):
            for path in _contract_files(index, node):
                candidates[path].add(owner)
    for path, wanted in candidates.items():
        for node in index.by_file.get(path, ()):
            if node.kind != NodeKind.CLASS or (cls := tracer.class_of(node.id)) is None:
                continue
            for nth, part in enumerate(_written_implements(cls)):
                for owner in wanted.intersection(_required_owners(tracer, (cls.module, part, None))):
                    paths[owner].setdefault(node.id, {})[nth] = part
    return paths


def _type_at(tracer: TsCallTracer, id_: str) -> ClassInfo | None:
    node = tracer.graph.get_node(id_)
    module = tracer.module(node.file_path) if node is not None else None
    if node is None or module is None:
        return None
    return tracer.class_of(node.id) or module.classes.get(node.name)


def _members_of(info: ClassInfo) -> dict[str, Node]:
    body = info.body
    if body is None and info.declaration is not None:
        body = info.declaration.child_by_field_name("body") or info.declaration.child_by_field_name("value")
    if body is None:
        return info.typed
    members = dict(info.typed)
    for member in body.named_children:
        if _is_static(member):
            continue
        name = _member_name(member)
        if name == "constructor":
            for parameter in _parameters(member):
                name = _text(parameter.child_by_field_name("pattern"))
                if info.declares(name) and any(
                    child.type == "accessibility_modifier" or child.type == "readonly" for child in parameter.children
                ):
                    members.setdefault(name, parameter)
        elif name:
            members[name] = member
    return members


def _is_abstract(member: Node) -> bool:
    return member.type == "abstract_method_signature" or any(child.type == "abstract" for child in member.children)


def _merged_interfaces(tracer: TsCallTracer, cls: ClassInfo) -> list[ClassInfo]:
    """Same-scope interfaces augment a named class's instance side, including their bases."""
    declaration = cls.declaration
    if cls.whose is not None or declaration is None or declaration.type not in ("class_declaration", "abstract_class_declaration"):
        return []
    outer = declaration.parent
    while outer is not None and outer.type in ("export_statement", "ambient_declaration"):
        outer = outer.parent
    if outer is None:
        return []
    interfaces = []
    for statement in outer.named_children:
        candidate = statement.child_by_field_name("declaration") if statement.type == "export_statement" else statement
        if candidate is not None and candidate.type == "interface_declaration" and _text(candidate.child_by_field_name("name")) == cls.name:
            if (interface := tracer.shape_info(cls.module, candidate)) is not None:
                interfaces.append(interface)
    return interfaces


def _class_member_ways(tracer: TsCallTracer, cls: ClassInfo, name: str) -> list[list[ClassInfo]] | None:
    ways = tracer._ways(cls, name)
    if ways or cls.whose is not None:
        return ways
    seen: set[ClassInfo] = set()
    current: ClassInfo | None = cls
    while current is not None and current not in seen:
        seen.add(current)
        interfaces = tracer.worked_out((current, "merged contract interfaces"), partial(_merged_interfaces, tracer, current)) or ()
        for interface in interfaces:
            inherited = tracer._ways(interface, name)
            if inherited:
                return inherited
            if inherited is None:
                ways = None
        current = tracer.base_of(current)
    return ways


_MEMBER_MAPPERS = frozenset({"Omit", "Pick", "Partial", "Required"})


class _UnreadParent(NamedTuple):
    identity: tuple[tuple[str, ...], frozenset[tuple[str, ...]]]
    required: frozenset[tuple[str, str, str]]


class _ContractMembers(NamedTuple):
    names: dict[str, bool]
    unread: frozenset[_UnreadParent | None] = frozenset()

    @property
    def complete(self) -> bool:
        return not self.unread


_UNREAD_CONTRACT = _ContractMembers({}, frozenset({None}))


def _unread_parent(tracer: TsCallTracer, module: Module, syntax: Node | None) -> frozenset[_UnreadParent | None]:
    """Keep the parent's identity separate from the requirements of its written type arguments."""
    if syntax is None:
        return _UNREAD_CONTRACT.unread
    bindings: set[tuple[str, ...]] = set()
    required: set[tuple[str, str, str]] = set()
    tokens: list[str] = []
    maps_members = syntax.type == "generic_type" and tracer.library_type(module, syntax)[0] in _MEMBER_MAPPERS
    pending = [(syntax, False)]
    while pending:
        part, argument = pending.pop()
        if part.type == "comment":
            continue
        if part.child_count:
            member_argument = argument or (maps_members and part.type == "type_arguments")
            pending.extend((child, member_argument) for child in reversed(part.children))
        else:
            tokens.append(_text(part))
        if part.type not in ("identifier", "type_identifier", "nested_type_identifier", "member_expression"):
            continue
        bound = tracer.bind_reference(module, part)
        if bound is None:
            if (imported := module.imports.get(_text(part))) is not None:
                bindings.add(("import", *imported))
            continue
        if bound[0] == "package":
            bindings.add(("package", bound[1], bound[2]))
            continue
        held = tracer.held_by(bound)
        if held is None:
            continue
        _, source, name = held
        key = source.path, name
        bindings.add(key)
        if argument and (info := source.classes.get(name)) is not None:
            required.update(
                (*key, member)
                for member, declaration in _members_of(info).items()
                if not _is_optional(declaration) and not info.hides(member)
            )
    return frozenset({_UnreadParent((tuple(tokens), frozenset(bindings)), frozenset(required))})


def _public_members(tracer: TsCallTracer, info: ClassInfo | None) -> _ContractMembers:
    """Names of the effective public members, with whether each one is required."""
    if info is None:
        return _UNREAD_CONTRACT
    return tracer.worked_out((info, "public contract members"), partial(_read_public_members, tracer, info)) or _UNREAD_CONTRACT


def _returned_type(tracer: TsCallTracer, info: ClassInfo, keys: frozenset[str]) -> _ReturnedType | None:
    contract = _public_members(tracer, info)
    if contract.unread:
        return None
    required = frozenset(name for name, needed in contract.names.items() if needed)
    declaration = info.declaration
    body = declaration.child_by_field_name("body") if declaration is not None else None
    weak = (
        not required
        and bool(keys and contract.names)
        and keys.isdisjoint(contract.names)
        and info.heritage is None
        and not info.parts
        and body is not None
        and all(part.type in ("property_signature", "method_signature", "comment") for part in body.named_children)
        and not _merged_interfaces(tracer, info)
    )
    return _ReturnedType(required, required - keys - OBJECT_MEMBERS, weak)


def _read_public_members(tracer: TsCallTracer, info: ClassInfo) -> _ContractMembers:
    parent = tracer.base_of(info)
    inherited = (
        _public_members(tracer, parent)
        if parent is not None
        else _ContractMembers({}, _unread_parent(tracer, info.module, info.heritage) if info.heritage is not None else frozenset())
    )
    sources = [inherited]
    for interface in _merged_interfaces(tracer, info):
        sources.append(_public_members(tracer, interface))
    for part in info.parts:
        stands = info.stands_in(part) if info.stands else {}
        written = info.module, part, _known(info.module, stands) if stands else None
        sources.append(_part_members(tracer, written))
    members: dict[str, bool] = {}
    for source in sources:
        for name, required in source.names.items():
            members[name] = members.get(name, False) or required
    own = _members_of(info)
    for name in own.keys() | info.fields.keys():
        if info.hides(name):
            members.pop(name, None)
            continue
        member = own.get(name)
        required = member is None or not _is_optional(member)
        members[name] = required or (info.joined and members.get(name, False))
    return _ContractMembers(members, frozenset().union(*(source.unread for source in sources)))


def _part_members(tracer: TsCallTracer, written: _Type) -> _ContractMembers:
    module, syntax, given = written
    if syntax is None:
        return _UNREAD_CONTRACT
    return (
        tracer.worked_out((module.path, syntax.id, given, "written contract members"), partial(_read_part_members, tracer, written))
        or _UNREAD_CONTRACT
    )


def _read_part_members(tracer: TsCallTracer, written: _Type) -> _ContractMembers:
    alternatives = []
    for module, syntax, given in _Ends(tracer, [written], apart=True, left=_MEMBER_MAPPERS).found:
        library, args = tracer.library_type(module, syntax) if syntax is not None and syntax.type == "generic_type" else ("", [])
        if library in ("Partial", "Required") and len(args) == 1:
            part = _part_members(tracer, (module, args[0], given))
            unread = _unread_parent(tracer, module, syntax) if part.unread else frozenset()
            members = _ContractMembers(dict.fromkeys(part.names, library == "Required"), unread)
        elif library in ("Omit", "Pick") and len(args) == 2:
            part = _part_members(tracer, (module, args[0], given))
            keys = (module, args[1], given)
            complete, kept = part.complete, {}
            for name, required in part.names.items():
                listed = tracer.has_key(keys, name)
                complete &= listed is not None
                if listed is (library == "Pick"):
                    kept[name] = required
            members = _ContractMembers(kept, frozenset() if complete else _unread_parent(tracer, module, syntax))
        else:
            ty = tracer._ty_of([(module, syntax, given)])
            members = (
                _public_members(tracer, ty[1])
                if ty is not None and ty[0] == "class"
                else _ContractMembers({}, _unread_parent(tracer, module, syntax))
            )
        alternatives.append(members)
    if not alternatives:
        return _UNREAD_CONTRACT
    shared = set(alternatives[0].names)
    for alternative in alternatives[1:]:
        shared &= alternative.names.keys()
    return _ContractMembers(
        {name: all(members.names[name] for members in alternatives) for name in shared},
        frozenset().union(*(members.unread for members in alternatives)),
    )


def _abstract_members(tracer: TsCallTracer, parent: ClassInfo | None) -> set[str]:
    """Abstract requirements that the class hierarchy has yet to implement."""
    known: dict[str, Node] = {}
    seen: set[ClassInfo] = set()
    while parent is not None and parent not in seen:
        seen.add(parent)
        for name, declaration in _members_of(parent).items():
            known.setdefault(name, declaration)
        parent = tracer.base_of(parent)
    return {name for name, declaration in known.items() if _is_abstract(declaration) and not _is_optional(declaration)}


def _unread_requirements_changed(
    tracer: TsCallTracer,
    cls: ClassInfo,
    abstract: bool,
    before: dict[str, _ContractMembers],
    after: dict[str, _ContractMembers],
) -> bool:
    for type_id, contract in after.items():
        previous = before.get(type_id, _UNREAD_CONTRACT)
        parents = {parent.identity: parent.required for parent in previous.unread if parent is not None}
        for parent in contract.unread:
            if parent is None or parent.identity not in parents:
                return True
            for _, _, name in sorted(parent.required - parents[parent.identity]):
                ways = _class_member_ways(tracer, cls, name)
                if ways is None or not any(_supplies_requirement(way[-1], name, abstract, True) for way in ways):
                    return True
    return False


def _primitive(annotation: Node | None) -> str:
    if annotation is not None and annotation.type == "type_annotation" and annotation.named_children:
        annotation = annotation.named_children[-1]
    return _text(annotation) if annotation is not None and annotation.type == "predefined_type" else ""


def _incompatible_override(tracer: TsCallTracer, module: Module, owner: ClassInfo, kept: Node, name: str) -> bool:
    """Only report a conflict proved by the declarations. A method parameter is bivariant."""
    signatures = owner.functions.get(name, ())
    if len(signatures) != 1:
        return False
    parent = signatures[0]
    if any(c.type == "accessibility_modifier" and _text(c) == "private" for c in parent.children):
        return True
    old, new = _parameters(parent), _parameters(kept)
    if not any(_is_rest(p) for p in old):
        for index in range(len(old), minimum_arguments(new, override=True)):
            # A trailing void argument can be omitted, including through an alias in the overriding module.
            annotation = _parameter_type(kept, index)
            if annotation is None and (index >= len(new) or _is_rest(new[index])):
                continue
            if tracer.takes_void(module, annotation) is False:
                return True
    primitives = {"string", "number", "boolean", "symbol", "bigint"}
    for a, b in [(p.child_by_field_name("type"), q.child_by_field_name("type")) for p, q in zip(old, new)] + [
        (parent.child_by_field_name("return_type"), kept.child_by_field_name("return_type"))
    ]:
        x, y = _primitive(a), _primitive(b)
        if x in primitives and y in primitives and x != y:
            return True
    return False


def _missing_requirements(
    base: TsCallTracer,
    tracer: TsCallTracer,
    previous: ClassInfo,
    cls: ClassInfo,
    before_implemented: dict[str, _ContractMembers],
    implemented: dict[str, _ContractMembers],
    extends: bool,
) -> tuple[list[str], bool]:
    before = {name for contract in before_implemented.values() for name, required in contract.names.items() if required}
    after = {name for contract in implemented.values() for name, required in contract.names.items() if required}
    new_public = after - before
    abstract = cls.declaration is not None and cls.declaration.type == "abstract_class_declaration"
    new_abstract = (
        _abstract_members(tracer, tracer.base_of(cls)) - _abstract_members(base, base.base_of(previous))
        if extends and not abstract
        else set()
    )
    missing = []
    for name in sorted(new_public | new_abstract):
        ways = _class_member_ways(tracer, cls, name)
        if ways is not None and not any(_supplies_requirement(way[-1], name, abstract, name in new_public) for way in ways):
            missing.append(name)
    return missing, not missing and _unread_requirements_changed(tracer, cls, abstract, before_implemented, implemented)


def _supplies_requirement(owner: ClassInfo, name: str, abstract: bool, implements: bool) -> bool:
    member = _members_of(owner).get(name)
    if implements and owner.hides(name):
        return False
    return member is None or (not _is_optional(member) and (abstract or not _is_abstract(member)))


_SCALAR_TYPES = frozenset({"string", "number", "bigint", "symbol"})
_Scalar = tuple[str, str | None]  # a literal value, or an unrestricted scalar kind


def _literal_scalar(node: Node) -> _Scalar | None:
    kind = _LITERAL_TYPES.get(node.type)
    if kind == "string":
        value = string_value(node)
        return (kind, value) if value is not None else None
    if kind == "boolean":
        return kind, node.type
    return (kind, None) if kind is not None else None


def _scalars(tracer: TsCallTracer, module: Module, annotation: Node) -> set[_Scalar]:
    """The scalar alternatives of a fully resolved annotation."""
    ends = _Ends(tracer, [(module, annotation, None)])
    found = set()
    for (_, part, _), is_open in zip(ends.found, ends.is_open, strict=True):
        if part is None or is_open:
            return set()
        if part.type == "predefined_type":
            name = _text(part)
            if name == "boolean":
                found.update((("boolean", "true"), ("boolean", "false")))
            elif name in _SCALAR_TYPES:
                found.add((name, None))
            else:
                return set()
        elif part.type == "literal_type" and part.named_children and (literal := _literal_scalar(part.named_children[0])) is not None:
            found.add(literal)
        else:
            return set()
    return found


def _wrong_member_type(
    tracer: TsCallTracer,
    needed_module: Module,
    needed: Node | None,
    supplied_module: Module,
    supplied: Node | None,
    value: Node | None = None,
    *,
    parameter: bool = False,
) -> bool:
    if needed is None:
        return False
    wanted = _scalars(tracer, needed_module, needed)
    if not wanted:
        return False
    annotation = supplied if supplied is not None else _cast_type(value)
    if annotation is not None:
        held = _scalars(tracer, supplied_module, annotation)
        if not held:
            return False
        if parameter:
            return (
                wanted.isdisjoint(held)
                and all((kind, None) not in wanted for kind, _ in held)
                and all((kind, None) not in held for kind, _ in wanted)
            )
        return any((kind, value) not in wanted and (kind, None) not in wanted for kind, value in held)
    if value is None or _cast_at(value):
        return False
    literal = unwrap_expression(value)
    if literal is None:
        return False
    if (known := _literal_scalar(literal)) is not None and known[1] is not None:
        return known not in wanted and (known[0], None) not in wanted
    return tracer.takes(needed_module, needed, literal) is False


def _wrong_signature(tracer: TsCallTracer, need: ClassInfo, expected: Node, held: Module, actual: Node) -> bool:
    asked, offered = _parameters(expected), _parameters(actual)
    if _asks_for_no_more(actual, expected) is False and sum(
        _is_required(param) and tracer.takes_void(held, param.child_by_field_name("type")) is False for param in offered
    ) > len(asked):
        return True
    for i in range(min(len(asked), len(offered))):
        if _wrong_member_type(tracer, need.module, _parameter_type(expected, i), held, _parameter_type(actual, i), parameter=True):
            return True
    body = actual.child_by_field_name("body")
    value = body if body is not None and body.type != "statement_block" else None
    if body is not None and body.type == "statement_block":
        statements = [child for child in body.named_children if child.type != "comment"]
        if len(statements) == 1 and statements[0].type == "return_statement":
            value = next((child for child in statements[0].named_children if child.type != "comment"), None)
    return _wrong_member_type(
        tracer, need.module, expected.child_by_field_name("return_type"), held, actual.child_by_field_name("return_type"), value
    )


def _incompatible_requirement(tracer: TsCallTracer, required: ClassInfo, supplied: ClassInfo, name: str) -> bool:
    member = _members_of(required).get(name)
    actual = _members_of(supplied).get(name)
    if member is None or actual is None:
        return False
    if member.type == "method_signature":
        expected = required.functions.get(name, ())
        offered = _overloads(supplied.module, supplied.functions.get(name, []))
        return bool(offered) and any(
            all(fn is not None and _wrong_signature(tracer, required, signature, module, fn) for module, fn in offered)
            for signature in expected
        )
    return _wrong_member_type(
        tracer,
        required.module,
        member.child_by_field_name("type"),
        supplied.module,
        actual.child_by_field_name("type"),
        actual.child_by_field_name("value"),
    )


def _introduced_requirement(
    tracer: TsCallTracer,
    cls: ClassInfo,
    required: ClassInfo,
    name: str,
    before: Mapping[str, _ContractMembers],
    after: Mapping[str, _ContractMembers],
) -> str:
    if any(contract.names.get(name) for contract in before.values()) or not any(contract.names.get(name) for contract in after.values()):
        return ""
    ways = _class_member_ways(tracer, cls, name)
    if ways is None:
        return ""
    abstract = cls.declaration is not None and cls.declaration.type == "abstract_class_declaration"
    held = [way[-1] for way in ways if _supplies_requirement(way[-1], name, abstract, True)]
    if not held:
        return "lacks required member"
    if all(_incompatible_requirement(tracer, required, supplier, name) for supplier in held):
        return "has incompatible required member"
    return ""


def recheck_member_declarations(
    ctx: Context, owners: Mapping[str, tuple[str, str]], requirements: Mapping[str, tuple[str, str]], read: MemberRecheck
) -> tuple[list[Finding], set[tuple[str, str]]]:
    """A retained declaration can fail a class contract without referring to the removed member."""
    from code_intel.review.checks import _now  # the existing snapshot correspondence for moved types

    aliases = {
        node.id: current
        for node in ctx.bix.symbols.values()
        if node.kind == NodeKind.TYPE_ALIAS
        and ctx.changed_file(node.file_path)
        and ctx.names.ts.reads(node.file_path)
        and node.file_path not in ctx.names.ignored_removed
        and (current := _now(ctx, node)) is not None
    }
    if not (owners or requirements or aliases) or not _snapshots_available(ctx):
        return [], set()
    members = {**owners, **requirements}
    base_owners = {old for old, _ in members.values()} | aliases.keys()
    findings: dict[tuple[str, int], Finding] = {}
    uncertain: set[tuple[str, str]] = set()
    base = read.base
    links = _contract_aliases(base, ctx.bix, _heritage_aliases(ctx.bix))
    base_paths = {owner: _class_paths(ctx.bix, owner, links) for owner in base_owners}
    base_mapped = _required_paths(base, ctx.bix, base_owners)
    if not any(base_paths.values()) and not any(base_mapped.values()):
        return [], set()
    head = read.head
    head_owners = {current for _, current in members.values()} | set(aliases.values())
    links = _contract_aliases(head, ctx.hix, _heritage_aliases(ctx.hix))
    head_paths = {owner: _class_paths(ctx.hix, owner, links) for owner in head_owners}
    head_mapped = _required_paths(head, ctx.hix, head_owners)
    candidates = [
        *[(sid, ctx.bix.nodes[sid].name, old, current) for sid, (old, current) in owners.items()],
        *[(sid, ctx.hix.nodes[sid].name, old, current) for sid, (old, current) in requirements.items()],
    ]
    known = {(old, name) for _, name, old, _ in candidates}
    for old, current in sorted(aliases.items()):
        if (base_paths[old] or base_mapped[old]) and (head_paths[current] or head_mapped[current]):
            before = _public_members(base, _type_at(base, old))
            after = _public_members(head, _type_at(head, current))
            if after.complete:
                candidates.extend(
                    (old, name, old, current) for name in sorted(before.names.keys() - after.names.keys()) if (old, name) not in known
                )
    for sid, name, old, current in candidates:
        required = _type_at(head, current) if sid in requirements else None
        if sid in requirements and required is None:
            continue
        for old_class in sorted(base_paths[old].keys() | base_mapped[old].keys()):
            if (new_class := _now(ctx, ctx.bix.nodes[old_class])) is None:
                continue
            direct = head_paths[current].get(new_class, set())
            mapped = head_mapped[current].get(new_class, {})
            if not (direct or mapped) or (cls := _type_at(head, new_class)) is None or (previous := _type_at(base, old_class)) is None:
                continue
            if cls.declaration is None or not _module_is_checked(cls.module):
                continue
            path = ctx.hix.nodes[new_class].file_path
            namespace = _class_namespace(cls.declaration)
            class_name = f"{namespace}.{cls.name}" if namespace else cls.name
            extends = None in direct
            if extends and cls.body is not None:
                for kept in cls.body.named_children:
                    if _member_name(kept) != name or not any(child.type == "override_modifier" for child in kept.children):
                        continue
                    side = "static" if _is_static(kept) else "class"
                    parent = head.base_of(cls.side(side))
                    inherited = _class_member_ways(head, parent, name) if parent is not None else None
                    if inherited is None:
                        # The old IMPLEMENTS link is no proof that the parent lost this method.
                        continue
                    if inherited and _incompatible_override(head, cls.module, inherited[0][-1], kept, name):
                        _declaration_error(
                            ctx,
                            findings,
                            sid,
                            name,
                            path,
                            cls.module,
                            kept,
                            f"`{cls.name}.{name}` is incompatible with the inherited declaration",
                        )
                    elif not inherited:
                        base_parent = base.base_of(previous.side(side))
                        if base_parent is not None and _class_member_ways(base, base_parent, name):
                            _declaration_error(
                                ctx,
                                findings,
                                sid,
                                name,
                                path,
                                cls.module,
                                kept,
                                f"`{class_name}` has no inherited member `{name}` to override",
                            )
            if required is None and (not _class_member_ways(base, previous, name) or not _class_member_ways(head, cls, name)):
                continue
            before_implemented = _implemented_contracts(
                base, ctx.bix, old_class, previous, base_paths[old].get(old_class, set()), base_mapped[old].get(old_class, {})
            )
            implemented = _implemented_contracts(head, ctx.hix, new_class, cls, direct, mapped)
            if required is not None:
                if problem := _introduced_requirement(head, cls, required, name, before_implemented, implemented):
                    _declaration_error(
                        ctx, findings, sid, name, path, cls.module, cls.declaration, f"`{class_name}` {problem} `{name}`", added=True
                    )
                continue
            missing, unknown = _missing_requirements(base, head, previous, cls, before_implemented, implemented, extends)
            if unknown:
                uncertain.add((sid, old_class))
            if missing:
                names = ", ".join(f"`{missing_name}`" for missing_name in missing)
                _declaration_error(
                    ctx, findings, sid, name, path, cls.module, cls.declaration, f"`{class_name}` lacks required member {names}"
                )
    return list(findings.values()), uncertain


def _implemented_contracts(
    tracer: TsCallTracer, index: Index, class_id: str, cls: ClassInfo, direct: set[str | None], mapped: Mapping[int, Node]
) -> dict[str, _ContractMembers]:
    """Read the clauses the class actually writes, including their type arguments."""
    written = list(_written_implements(cls))
    contracts = {
        edge.target_id: _part_members(tracer, (cls.module, written[nth], None)) if 0 <= nth < len(written) else _UNREAD_CONTRACT
        for edge in index.outgoing.get(class_id, ())
        if edge.type == EdgeType.IMPLEMENTS and edge.target_id in direct
        if isinstance(nth := (edge.metadata or {}).get("nth_base", 0), int)
    }

    contracts.update((f"implements:{nth}", _part_members(tracer, (cls.module, part, None))) for nth, part in mapped.items())
    return contracts


def _declaration_error(
    ctx: Context,
    findings: dict[tuple[str, int], Finding],
    sid: str,
    name: str,
    path: str,
    module: Module,
    at: Node,
    problem: str,
    *,
    added: bool = False,
) -> None:
    line = (at.start_point.row if module.code is None else module.code.written_at(at.start_byte)[0]) + 1
    if _SUPPRESSED.match(ctx.head.line(path, line - 1)):
        return
    site = Evidence(
        path,
        line,
        problem,
        ctx.head.line(path, line).strip()[:160],
        "RIGHT",
        f"the TypeScript contract requires `{name}`" if added else "the TypeScript contract changed while this class kept the old member",
        ctx.in_diff(path, line),
    )
    # The declaration has its own location and remedy, even when callers of the old member also break.
    context = (
        f"`{name}` became required by the TypeScript contract." if added else f"The TypeScript contract changed when `{name}` was removed."
    )
    if (existing := findings.get((path, line))) is None:
        findings[path, line] = Finding(
            "removed-still-referenced", "error", 0.95, problem, context, path, line, evidence=[site], facts={"member": sid}
        )
    elif all(proof.note != problem for proof in existing.evidence):
        existing.evidence.append(site)
    ctx.told.setdefault(name, {}).setdefault(sid, []).append((path, line))


class _Use(NamedTuple):
    member: str
    path: str
    line: int
    column: int | None


@dataclass
class MemberUses:
    broken: set[tuple[str, int]] = field(default_factory=set)
    open: set[tuple[str, int]] = field(default_factory=set)
    settled: set[tuple[str, int]] = field(default_factory=set)


def _additional_type_sources(ctx: Context) -> set[str]:
    folder, ref = ctx.head.where_git_looks
    paths = (set(ctx.head.files) - ctx.hix.walked) | {path for path, _, _ in lines_with(folder, ref, ("is",))}
    return {path for path in paths if ctx.names.ts.reads(path)}


def _edited_place(change: FileDiff, line: int, column: int, name: str) -> tuple[int, int] | None:
    """Map a member token that survived an edit. Ambiguous matches do not identify a former use."""
    hunk = change.hunk_for_old(line)
    if hunk is None or line not in hunk.removed:
        return None
    old = hunk.removed[line]
    width = len(name) + (2 if old[column : column + 1] in ("'", '"', "`") else 0)
    matches = [
        (new_line, block.b + column - block.a)
        for new_line, new in hunk.added.items()
        for block in SequenceMatcher(None, old, new, autojunk=False).get_matching_blocks()
        if block.a <= column and block.a + block.size >= column + width
    ]
    return matches[0] if len(matches) == 1 else None


def recheck_members(
    ctx: Context,
    owners: Mapping[str, tuple[str, str]],
    legacy: Mapping[str, set[tuple[str, int]]],
    read: MemberRecheck,
) -> dict[str, MemberUses]:
    """Ask again at the mapped head sites of named base uses, grouped by source file."""
    if not owners or not _snapshots_available(ctx):
        # The checks also run on a retained graph after its snapshot folders have closed.
        return {}
    before = ctx.diff.by_old()
    sites: dict[str, dict[tuple[int, int | None, str], set[_Use]]] = defaultdict(lambda: defaultdict(set))
    unplaced: dict[str, dict[tuple[int, int | None, str], set[str]]] = defaultdict(lambda: defaultdict(set))
    result = {sid: MemberUses() for sid in owners}

    def keep(sid: str, source: str, old_line: int, old_column: int | None) -> None:
        member = ctx.bix.nodes[sid]
        changed = before.get(source)
        column = old_column
        path, line = (changed.new_path, changed.map_line(old_line)) if changed else (source, old_line)
        if old_column is None and (
            line is None
            or len(
                re.findall(
                    rf"(?<![\w$]){re.escape(member.name)}(?![\w$])",
                    ctx.base.line(source, old_line),
                )
            )
            != 1
        ):
            unplaced[source][old_line, None, member.name].add(sid)
            return
        if line is None and changed and path and column is not None:
            if fixed := _edited_place(changed, old_line, column, member.name):
                line, column = fixed
        if path in ctx.hix.walked and line is not None:
            sites[path][line, column, member.name].add(_Use(sid, source, old_line, old_column))

    for sid in owners:
        member = ctx.bix.nodes[sid]
        for edge in (*ctx.bix.incoming.get(sid, ()), *ctx.bix.other_in.get(sid, ())):
            if edge.type not in _LINKS or (source := ctx.bix.nodes.get(edge.source_id)) is None:
                continue
            unnamed = (edge.metadata or {}).get("unnamed", ())
            for old_line, *at in places_of(edge.metadata):
                column = at[0] if at else None
                if column is None and old_line in unnamed:
                    continue
                keep(sid, source.file_path, old_line, column)
        for path, line in legacy.get(sid, ()):
            if path in ctx.hix.walked:
                sites[path][line, None, member.name].add(_Use(sid, "", 0, None))
    if unplaced:
        wanted_base: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
        for path, places in unplaced.items():
            for (_, _, name), members in places.items():
                wanted_base[path][name].update(owners[sid][0] for sid in members)

        def recover(path: str, line: int, column: int | None, name: str, answers: list[MemberType] | None, _: bool) -> None:
            if column is None or not answers:
                return
            supplied = set().union(*(answer.supplied_by for answer in answers))
            for sid in unplaced[path].get((line, None, name), ()):
                if owners[sid][0] in supplied:
                    keep(sid, path, line, column)

        observe_members(read.base, wanted_base, recover, sites=unplaced, narrow=False)

    if not sites:
        return result

    wanted: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    pending: dict[str, dict[tuple[int, int | None, str], set[_PendingMember]]] = defaultdict(lambda: defaultdict(set))

    def observe(path: str, line: int, column: int | None, name: str, answers: list[MemberType] | None, proven_site: bool) -> None:
        for use in sites[path].get((line, column, name), set()) | sites[path].get((line, None, name), set()):
            sid = use.member
            if answers is None or _SUPPRESSED.match(ctx.head.line(path, line - 1)):
                result[sid].settled.add((path, line))
                continue
            owner = owners[sid][1]
            related = [answer for answer in answers if answer.owner == owner or owner in answer.bases]
            absent = frozenset(answer.owner for answer in related if answer.owner is not None and answer.has is False)
            if absent:
                missing = (len(set(answers)) == 1 and (owner in absent or answers[0].narrowed)) or all(
                    answer.narrowed and answer.has is False for answer in answers
                )
                if use.path and proven_site and missing:
                    returns = tuple(answer.returned for answer in answers if answer.returned is not None)
                    pending[use.path][use.line, use.column, name].add(_PendingMember(sid, path, line, absent, returns))
                else:
                    result[sid].open.add((path, line))
            elif (
                not answers
                or all(answer.owner is None and answer.has is None for answer in answers)
                or any(answer.has is None for answer in related)
            ):
                result[sid].open.add((path, line))
            else:
                result[sid].settled.add((path, line))

    for path, targets in sites.items():
        for (_, _, name), uses in targets.items():
            wanted[path][name].update(owners[use.member][1] for use in uses)
    observe_members(read.head, wanted, observe, sites=sites)
    if pending:
        competing = _competing_names(
            ctx.head,
            {ctx.hix.nodes[owners[sid][1]].name for targets in pending.values() for hits in targets.values() for sid, *_ in hits},
            ctx.names.ts.reads,
        )
        _confirm_receivers(ctx, owners, pending, result, competing, read.base)
    return result


class _PendingMember(NamedTuple):
    sid: str
    path: str
    line: int
    absent: frozenset[str]
    returns: tuple[_ReturnedType, ...]


def _confirm_receivers(
    ctx: Context,
    owners: Mapping[str, tuple[str, str]],
    pending: Mapping[str, Mapping[tuple[int, int | None, str], set[_PendingMember]]],
    result: Mapping[str, MemberUses],
    competing: set[str],
    base: TsCallTracer,
) -> None:
    """A former reference only proves a break if its actual receiver remains the same declaration."""
    from code_intel.review.checks import _now  # checks uses this module to ask about removed members

    wanted: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    unresolved = {candidate for sites in pending.values() for hits in sites.values() for candidate in hits}

    def observe(path: str, line: int, column: int | None, name: str, answers: list[MemberType] | None, _proven_site: bool) -> None:
        if answers is None:
            return
        for candidate in pending[path].get((line, column, name), set()) | pending[path].get((line, None, name), set()):
            sid, local, at, absent, returns = candidate
            owner = owners[sid][0]
            previous = {
                current
                for answer in answers
                if answer.owner is not None
                and owner in answer.supplied_by
                and (node := ctx.bix.nodes.get(answer.owner)) is not None
                and (current := _now(ctx, node)) is not None
            }
            if previous:
                unresolved.discard(candidate)
                if previous & absent:
                    before = frozenset(name for answer in answers if answer.returned is not None for name in answer.returned.required)
                    still_proven = not returns or (
                        all(answer.returned is not None for answer in answers)
                        and all(answer.weak_mismatch or answer.missing - before for answer in returns)
                    )
                    if not still_proven or ctx.hix.nodes[owners[sid][1]].name in competing:
                        result[sid].open.add((local, at))
                    else:
                        result[sid].broken.add((local, at))
                else:
                    result[sid].settled.add((local, at))

    for path, sites in pending.items():
        for (_, _, name), hits in sites.items():
            wanted[path][name].update(owners[sid][0] for sid, *_ in hits)
    observe_members(base, wanted, observe, sites=pending, narrow=False)
    for candidate in unresolved:
        result[candidate.sid].open.add((candidate.path, candidate.line))
