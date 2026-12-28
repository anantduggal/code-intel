"""Python's fields: their symbols, and what a place in the source does with one. Whose field a name is, a type checker says
(:mod:`pipeline.py_fields`) or the call tracer's own rules do (:mod:`pipeline.call_tracer`); both make the same symbols and links here."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import replace
from typing import NamedTuple

import tree_sitter_python
from tree_sitter import Language, Query, QueryCursor
from tree_sitter import Node as SyntaxNode

from code_intel.constants import CLASS_FIELD_OWNER, FIELD_OVERRIDE_READ, FIELD_RUNTIME_FALLBACK, MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph, joined_places, without_the_name
from code_intel.models import Edge, Node
from pipeline.languages.of_file import LANGUAGE
from pipeline.py_declared_types import name_text, runtime_condition, scope_statements, typing_only_lines
from pipeline.py_reaching import class_bindings, class_definition_name
from pipeline.source import Places

TIER = "field"


def link_class_field_values(graph: KnowledgeGraph) -> None:
    """Route class-body bindings after both declarations and uses of fields are known."""
    nodes = {n.id: n for n in graph.iter_nodes() if n.kind == NodeKind.FIELD}
    if not nodes:
        return
    reads: dict[str, list[Edge]] = defaultdict(list)
    bases: dict[str, set[str]] = defaultdict(set)
    old = []
    for edge in graph.get_edges(edge_type=EdgeType.READS):
        if edge.metadata.get(FIELD_OVERRIDE_READ):
            old.append(edge)
        elif edge.target_id in nodes:
            reads[edge.target_id].append(edge)
    for edge in graph.get_edges(edge_type=EdgeType.WRITES):
        if edge.source_id in nodes and edge.target_id in nodes and edge.metadata.get(LANGUAGE) == "python":
            bases[edge.source_id].add(edge.target_id)  # Fields.declare records the inherited declaration this one replaces.

    def inherited(field: str) -> Iterator[str]:
        followed = {field}
        pending = sorted(bases[field])
        while pending:
            base = pending.pop()
            if base not in followed:
                yield base
                followed.add(base)
                pending.extend(sorted(bases[base] - followed))

    bound_fields: set[str] = set()
    for edge in graph.get_edges(edge_type=EdgeType.REFERENCES):
        if edge.metadata.get(FIELD_RUNTIME_FALLBACK):
            old.append(edge)
            continue
        if not (bindings := edge.metadata.get("class_fields")):
            continue
        owner = edge.metadata.get(CLASS_FIELD_OWNER, edge.source_id)
        destinations = [
            (field, implicit) for name, implicit in bindings if (field := f"{owner.rsplit(':', 1)[0]}.{name}:{NodeKind.FIELD}") in nodes
        ]
        if not destinations:
            continue
        if edge.source_id == owner:
            old.append(edge)
        for field, implicit in destinations:
            bound_fields.add(field)
            ancestry = list(inherited(field))
            metadata = {**edge.metadata, "class_fields": [[nodes[field].name, implicit]], CLASS_FIELD_OWNER: owner}
            if edge.source_id == owner:
                graph.add_edge(replace(edge, source_id=field, metadata=metadata))
            if implicit or not any(reads[key] for key in (field, *ancestry)):
                graph.add_edge(
                    replace(
                        edge,
                        source_id=owner,
                        confidence=min(edge.confidence, MAY_RUN),
                        metadata={**metadata, FIELD_RUNTIME_FALLBACK: True, "derived": True},
                    )
                )

    for field in sorted(bound_fields & bases.keys()):
        direct = {edge.source_id for edge in reads[field]}
        for base in inherited(field):
            for edge in reads[base]:
                if edge.source_id not in direct:
                    graph.add_edge(
                        replace(
                            edge,
                            target_id=field,
                            confidence=min(edge.confidence, MAY_RUN),
                            metadata={**edge.metadata, FIELD_OVERRIDE_READ: True},
                        )
                    )
    graph.remove_edges(old)


class Use(NamedTuple):
    """What one place does with the name that stands there."""

    reads: bool
    writes: bool
    value: str = ""  # what is written


class Declared(NamedTuple):
    """Where a class gives a field its name: in its body, or by ``self.x = ...`` in a method."""

    file: str
    line: int
    column: int  # in bytes
    qualified: str
    owner: str  # the id of the class
    name: str
    in_body: bool
    statement: SyntaxNode


def field_node(declared: Declared, node_id: str, owner: Node | None) -> Node:
    statement = declared.statement
    meta: dict[str, object] = {"owner": declared.owner}
    if written := written_type(statement):
        meta["type"] = written
    if default := default_of(statement):
        meta["default"] = default
    if owner is not None and (written_in := (owner.metadata or {}).get(LANGUAGE)) is not None:
        meta[LANGUAGE] = written_in
    return Node(
        id=node_id, name=declared.name, kind=NodeKind.FIELD, file_path=declared.file, start_line=statement.start_point[0] + 1,
        end_line=statement.end_point[0] + 1, qualified_name=f"{owner.qualified_name}.{declared.name}" if owner is not None else declared.qualified,
        source=one_line(statement), metadata=meta,
    )  # fmt: skip


def written_type(statement: SyntaxNode) -> str:
    return one_line(statement.child_by_field_name("type"))


def default_of(statement: SyntaxNode) -> str:
    return one_line(statement.child_by_field_name("right"))


#: The statements that set a name, with the field that holds the target and the one that holds what it gets.
_SETS = {
    "assignment": ("left", "right"), "for_statement": ("left", "right"), "for_in_clause": ("left", "right"),
    "named_expression": ("name", "value"), "keyword_argument": ("name", "value"),
}  # fmt: skip
_GROUPS = frozenset({"pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern", "as_pattern_target"})
#: ``del t.a, t.b``, ``del (t.a, [t.b])``: each of them is deleted.
_LISTS = frozenset({"expression_list", "tuple", "list", "parenthesized_expression"})


def use_of(name: SyntaxNode) -> Use:
    """Whether the place takes the value or sets it, and to what."""
    parent = name.parent
    node = parent if parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute") == name else name
    above = node.parent
    while above is not None and above.type in _GROUPS:
        node, above = above, above.parent
    if above is None:
        return Use(True, False)
    deleted: SyntaxNode | None = above
    while deleted is not None and deleted.type in _LISTS:
        deleted = deleted.parent
    if deleted is not None and deleted.type == "delete_statement":
        return Use(False, True, "del")
    if above.type == "augmented_assignment" and above.child_by_field_name("left") == node:
        return Use(True, True, f"{one_line(above.child_by_field_name('operator'))} {one_line(above.child_by_field_name('right'))}")
    if (assigned := set_on_a_type(node)) is not None:
        return Use(False, True, one_line(assigned))
    if above.type == "as_pattern" and above.child_by_field_name("alias") == node:
        return Use(False, True, one_line(above.named_children[0]))
    if above.type in _SETS and above.child_by_field_name(_SETS[above.type][0]) == node:
        value = one_line(above.child_by_field_name(_SETS[above.type][1]))
        return Use(False, bool(value), value)  # ``x: int`` alone sets nothing
    return Use(True, False)


def set_on_a_type(target: SyntaxNode) -> SyntaxNode | None:
    """The value of ``type(self).size = 4`` for its ``.size``. The parser takes the line for the statement ``type Size = ...``, which can only
    begin with a name."""
    written = target.parent
    statement = written.parent if target.type == "attribute" and written is not None and written.type == "type" else None
    if written is None or statement is None or statement.type != "type_alias_statement" or statement.child_by_field_name("left") != written:
        return None
    return statement.child_by_field_name("right")


def one_line(node: SyntaxNode | None, longest: int = 400) -> str:
    """The text of a syntax node as it is written, at most ``longest`` characters of it. Only a line break between its parts becomes a
    space: what stands in quotes stays, letter by letter."""
    text = node.text if node is not None else None  # a new copy each time it is asked for
    if node is None or text is None:
        return ""
    found, at = "", 0
    for start, end in _strings_in(node):
        found = (found + (_LINE_BREAK.sub(b" ", text[at:start]) + text[start:end]).decode("utf-8", errors="replace")).lstrip()
        at = end
        if len(found) >= longest:  # what comes behind it is seen by nobody, and a table of data goes on for megabytes
            return found[:longest]
    return (found + _LINE_BREAK.sub(b" ", text[at:]).decode("utf-8", errors="replace")).strip()[:longest]


_LINE_BREAK = re.compile(rb"\s*\n\s*")


def _strings_in(node: SyntaxNode) -> Iterator[tuple[int, int]]:
    """Where in the text of a node its strings stand, one behind the other: from byte, to byte."""
    todo = [node]
    while todo:
        part = todo.pop()
        if part.type == "string":
            yield part.start_byte - node.start_byte, part.end_byte - node.start_byte
        else:
            todo.extend(reversed(part.children))


#: Where a link stands: the line, and the column in characters of the field's own name. No column where a value gets into a field without its
#: name, by its position: ``Box(4)``.
Place = tuple[int] | tuple[int, int]


class FieldLinks:
    """The links to fields, one for each user, field and kind, with every place and what is written there."""

    def __init__(self) -> None:
        self._links: dict[tuple[str, str, EdgeType], tuple[dict[Place, bool], list[tuple[int, str]]]] = {}

    def add(self, source: str, target: str, kind: EdgeType, at: Place, value: str = "", sure: bool = True) -> None:
        places, values = self._links.setdefault((source, target, kind), ({}, []))
        places[at] = sure or places.get(at, False)
        if value:
            values.append((at[0], value))

    def into(self, graph: KnowledgeGraph) -> int:
        """A link is as sure as its surest place; one that is less sure says so itself."""
        for (source, target, kind), (places, values) in self._links.items():
            lines, surest = sorted({at[0] for at in places}), 1.0 if any(places.values()) else MAY_RUN
            each = ((at[0], at[1] if len(at) == 2 else None, 1.0 if sure else MAY_RUN) for at, sure in places.items())
            meta: dict[str, object] = {
                "resolution_tier": TIER, "language": "python", "lines": lines, "call_line": lines[0], "places": joined_places(each, below=surest),
            }  # fmt: skip
            if kind == EdgeType.WRITES:
                meta |= without_the_name((at[0], at[1] if len(at) == 2 else None) for at in places)
                meta["values"] = [list(value) for value in sorted(values)]
            graph.add_edge(Edge(source, target, kind, surest, meta))
        return len(self._links)


class Fields:
    """Which class has which field. ``lineage``: a class and those above it, in the order in which Python looks a name up."""

    def __init__(self, graph: KnowledgeGraph, lineage: Callable[[str], Sequence[str]], files: Collection[str]) -> None:
        self._graph, self._lineage, self._files = graph, lineage, files  # those whose fields are declared anew
        self._known = {n.id for n in graph.iter_nodes() if n.kind == NodeKind.FIELD and n.file_path not in files}
        self._in_body: dict[tuple[str, str], bool] = {}

    def of(self, line: Iterable[str], name: str) -> str | None:
        """The field ``name`` of the first of these classes that declares it: in its body, or first of all in a method."""
        by_method = None
        for owner in line:
            field = f"{owner.rsplit(':', 1)[0]}.{name}:{NodeKind.FIELD}"
            if field in self._known or self._in_body.get((owner, name)):
                return field
            by_method = field if (owner, name) in self._in_body else by_method
        return by_method

    def declare(self, declared: Sequence[Declared], links: FieldLinks, places: Callable[[str], Places]) -> dict[str, str]:
        """Puts these fields into the graph. Returns those that only a method of a subclass names, each with the field of the class above
        that it is. ``places``: of a file, by its path."""
        self._in_body |= {(each.owner, each.name): each.in_body for each in declared}
        self._graph.remove_nodes({n.id for n in self._graph.iter_nodes() if n.kind == NodeKind.FIELD and n.file_path in self._files})
        above: dict[str, str] = {}
        for each in declared:
            own = f"{each.file}:{each.qualified}:{NodeKind.FIELD}"
            up = self.of(self._lineage(each.owner)[1:], each.name)
            if up is not None and not each.in_body:
                above[own] = up
                continue
            self._graph.add_node(field_node(each, own, self._graph.get_node(each.owner)))
            if up is not None:
                links.add(own, up, EdgeType.WRITES, _stands(places(each.file).at(each.line - 1, each.column)), default_of(each.statement))
        return above


def _stands(at: Sequence[int]) -> Place:
    return at[0], at[1]


def where(places: Places, name: SyntaxNode | None, given: SyntaxNode) -> Place:
    """Where a field is used: at its ``name``, else on the line of what gets into it, or out of it, by its position."""
    return (given.start_point[0] + 1,) if name is None else _stands(places.of(name))


def given_to_fields(node: SyntaxNode, parameters: Sequence[tuple[str, bool]]) -> Iterator[tuple[str, SyntaxNode, bool]]:
    """What a call or a pattern gives to which field by its place, and by its name where the index does not say it; False: to one of
    several (``*row``, ``**row``)."""
    if node.type == "class_pattern":
        inside = [part for part in node.named_children if part.type == "case_pattern"]
        parts = [next((each for each in part.named_children if each.type == "keyword_pattern"), part) for part in inside]
    else:
        arguments = node.child_by_field_name("arguments")
        parts = arguments.named_children if arguments is not None and arguments.type == "argument_list" else [arguments or node]
    named = {one_line(part.named_children[0]) for part in parts if part.type in ("keyword_argument", "keyword_pattern")}
    free = [each for each in parameters if each[0] not in named]
    spread = False
    for part in parts:
        if part.type == "keyword_pattern":
            yield one_line(part.named_children[0]), part, True
        elif part.type == "dictionary_splat":
            yield from ((name, part, False) for name, _ in free)
        elif part.type not in ("keyword_argument", "comment"):
            spread = spread or part.type == "list_splat"
            by_place = [name for name, positional in free if positional]
            yield from ((name, part, not spread) for name in (by_place if spread else by_place[:1]))
            free = [each for each in free if spread or each[0] not in by_place[:1]]


_STORES = Query(
    Language(tree_sitter_python.language()),
    "[(assignment left: (_) @target) (augmented_assignment left: (_) @target) (for_statement left: (_) @target) (as_pattern_target (_) @target)]",
)


_CLASSES = Query(Language(tree_sitter_python.language()), "(class_definition) @class")


def class_field_bindings(body: SyntaxNode) -> dict[str, list[tuple[SyntaxNode, SyntaxNode]]]:
    """The assignments to each class field, in source order. Where a method shares the name, keep the assignments that can win."""
    candidates: dict[str, list[tuple[SyntaxNode, SyntaxNode]]] = defaultdict(list)
    defined: set[str] = set()
    conditional: set[str] = set()
    for statement, top in scope_statements(body):
        if (name := class_definition_name(statement)) is not None:
            if name.parent is not None and name.parent.type == "function_definition":
                defined.add(name_text(name))
            if not top:
                conditional.add(name_text(name))
        stored = statement.named_children[0] if statement.type == "expression_statement" and statement.named_children else None
        while stored is not None and stored.type == "assignment":  # ``a = b = 1``
            for name in _names_in(stored.child_by_field_name("left")):
                named = name_text(name)
                candidates[named].append((name, stored))
                if not top:
                    conditional.add(named)
            stored = stored.child_by_field_name("right")
    root = body
    while root.parent is not None:
        root = root.parent
    when = runtime_condition(root) if defined & conditional & candidates.keys() else None
    typing_only = typing_only_lines(root) if when is not None else []
    for name, entries in candidates.items():
        if name not in defined:
            continue
        bindings = {
            binding
            for binding in class_bindings(body, name.encode(), when)
            if not any(binding.start_point[0] + 1 in span for span in typing_only)
        }
        # A declaration for the checker still names a field when runtime code leaves the name alone.
        if bindings:
            candidates[name] = [(target, assignment) for target, assignment in entries if assignment in bindings]
    return candidates


def declared_in(path: str, classes: Mapping[int, str], definitions: Mapping[int, SyntaxNode], *, body_only: bool = False) -> list[Declared]:
    """The fields that the classes of a file name, each where it is named first: in the body, else by ``self.x = ...`` in a method.
    ``classes``: line -> the id of the class there; ``definitions``: line -> the ``class`` or ``def`` statement."""
    found: dict[tuple[str, str], Declared] = {}

    def note(owner: str, name: SyntaxNode, in_body: bool) -> None:
        statement = name
        while statement.parent is not None and statement.type not in ("assignment", "augmented_assignment", "block", "module"):
            statement = statement.parent
        named, qualified = name_text(name), owner.rsplit(":", 2)[1]
        written = statement if statement.type.endswith("assignment") else name
        found.setdefault(
            (owner, named),
            Declared(path, name.start_point[0] + 1, name.start_point[1], f"{qualified}.{named}", owner, named, in_body, written),
        )

    for line, owner in classes.items():
        body = definitions[line].child_by_field_name("body") if line in definitions else None
        for bindings in (class_field_bindings(body) if body is not None else {}).values():
            if bindings:
                note(owner, bindings[0][0], in_body=True)
    if body_only:
        return list(found.values())
    for line, owner in classes.items():
        stores = QueryCursor(_STORES).captures(definitions[line]).get("target", ()) if line in definitions else ()
        for target in sorted(stores, key=lambda node: node.start_byte):  # the search gives them in no fixed order
            for attribute in _attributes_in(target):
                held, name = attribute.child_by_field_name("object"), attribute.child_by_field_name("attribute")
                if (
                    held is not None
                    and name is not None
                    and held.type == "identifier"
                    and name_text(held) == _own_object(attribute, definitions[line])
                ):
                    note(owner, name, in_body=False)
    return list(found.values())


def names_declared(root: SyntaxNode) -> set[str]:
    """What the classes of a file call their fields."""
    definitions = {node.start_point[0] + 1: node for node in QueryCursor(_CLASSES).captures(root).get("class", ())}
    return {each.name for each in declared_in("", {line: f":{line}:" for line in definitions}, definitions)}


def _names_in(target: SyntaxNode | None) -> list[SyntaxNode]:
    """The names in the target of an assignment: ``a``, ``a, (b, *c)``; not ``a.b`` or ``a[0]``."""
    if target is None or target.type == "identifier":
        return [target] if target is not None else []
    return [name for part in target.named_children for name in _names_in(part)] if target.type in _GROUPS else []


def _attributes_in(target: SyntaxNode) -> list[SyntaxNode]:
    """The attributes that a target sets: not ``self.x`` in ``self.x[k] = v``, which stays the object that it is."""
    if target.type == "attribute":
        return [target]
    return [a for part in target.named_children for a in _attributes_in(part)] if target.type in _GROUPS else []


def _own_object(node: SyntaxNode, cls: SyntaxNode) -> str | None:
    """What the method of ``cls`` around ``node`` calls its own object, or its class; None in no method of it, and in a static one."""
    method, above = None, node.parent
    while above is not None and above != cls:
        if above.type == "class_definition":
            return None  # of a class inside this one
        method = above if above.type == "function_definition" else method
        above = above.parent
    parameters = method.child_by_field_name("parameters") if method is not None else None
    if method is None or parameters is None or not parameters.named_children:
        return None
    around = method.parent
    decorators = around.children if around is not None and around.type == "decorated_definition" else ()
    if any(each.type == "decorator" and name_text(each).startswith("@staticmethod") for each in decorators):
        return None
    first = parameters.named_children[0]
    name = first.child_by_field_name("name") or (first.named_children[0] if first.type == "typed_parameter" else first)
    return name_text(name) if name.type == "identifier" else None


def user_of(graph: KnowledgeGraph, path: str, node: SyntaxNode) -> str:
    """The innermost function or method around a place that the graph has; the file for code that runs when it loads."""
    names = list(_around(node))
    while names:
        for kind in (NodeKind.METHOD, NodeKind.FUNCTION):
            found = f"{path}:{'.'.join(names)}:{kind}"
            if graph.get_node(found) is not None:
                return found
        names.pop()
    return f"{path}:{path.rsplit('/', 1)[-1]}:{NodeKind.FILE}"


def _around(node: SyntaxNode) -> Iterator[str]:
    """The names of the classes and functions around a place, the outermost first. A header belongs to what is around it."""
    names = []
    child, above = node, node.parent
    while above is not None:
        if above.type in ("function_definition", "class_definition") and above.child_by_field_name("body") == child:
            names.append(one_line(above.child_by_field_name("name")))
        child, above = above, above.parent
    yield from reversed(names)
