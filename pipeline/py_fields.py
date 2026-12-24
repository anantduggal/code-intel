"""Python's fields, and who reads and who sets them, a constant too (docs: fields and constants in the graph).

Whose field a name is, a type checker says (``PythonAnswers``); without one there are none. What the place does with it, and in which
function, is read from the syntax tree.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path
from typing import NamedTuple

from tree_sitter import Node as SyntaxNode
from tree_sitter import Parser

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.call_tracer import PY_LANGUAGE, class_resolver
from pipeline.checker import Declaration, Span
from pipeline.languages.python_checker import PythonAnswers
from pipeline.parse_cache import cached_parse
from pipeline.source import read_source

TIER = "field"


class _Use(NamedTuple):
    """What one place does with the name that stands there."""

    reads: bool
    writes: bool
    value: str = ""  # what is written


class _Declared(NamedTuple):
    """Where a class gives a field its name: in its body, or by ``self.x = ...`` in a method."""

    place: Declaration
    owner: str  # the id of the class
    name: str
    in_body: bool
    statement: SyntaxNode


def add_fields(graph: KnowledgeGraph, root: Path, answers: PythonAnswers, files: Iterable[str]) -> int:
    """The fields that ``files`` declare and the links of their code to fields and constants. Returns the number of links."""
    asked = set(files)
    trees = {path: cached_parse(Parser(PY_LANGUAGE), read_source(root / path)).root_node for path in sorted(asked)}
    classes = class_resolver(graph, root)
    declared = [found for d in answers.variables if d.file in trees and (found := _declaration(graph, trees[d.file], d)) is not None]
    in_body = {(each.owner, each.name): each.in_body for each in declared}
    known = {n.id for n in graph.iter_nodes() if n.kind == NodeKind.FIELD and n.file_path not in asked}
    by_line = {(n.file_path, n.start_line): n.id for n in graph.iter_nodes() if n.kind == NodeKind.CLASS}

    def class_id(found: Declaration) -> str:
        """By its full name, or by its place: the calls report gives no other for a class in a function."""
        return f"{found.file}:{found.qualified}:{NodeKind.CLASS}" if found.qualified else by_line.get((found.file, found.line), "")

    def field_of(line: Iterable[str], name: str) -> str | None:
        """The field ``name`` of the first of these classes that declares it: in its body, or first of all in a method."""
        by_method = None
        for owner in line:
            field = f"{owner.rsplit(':', 1)[0]}.{name}:{NodeKind.FIELD}"
            if field in known or in_body.get((owner, name)):
                return field
            by_method = field if (owner, name) in in_body else by_method
        return by_method

    above: dict[str, str] = {}  # a field that only a method of a subclass names -> the field of the class above
    links: dict[tuple[str, str, EdgeType], tuple[set[int], list[tuple[int, str]], bool]] = {}

    def link(source: str, target: str, kind: EdgeType, line: int, value: str = "", sure: bool = True) -> None:
        lines, values, certain = links.setdefault((source, target, kind), (set(), [], True))
        lines.add(line)
        if value:
            values.append((line, value))
        links[source, target, kind] = lines, values, certain and sure

    for each in declared:
        own, line = f"{each.place.file}:{each.place.qualified}:{NodeKind.FIELD}", each.place.line
        up = field_of(classes._lineage(each.owner)[1:], each.name)
        if up is not None and not each.in_body:
            above[own] = up
            continue
        graph.add_node(_field(each, own))
        if up is not None:
            link(own, up, EdgeType.WRITES, line, _default(each.statement))
        for used in sorted(classes.type_classes(written, each.place.file)) if (written := _type(each.statement)) else ():
            graph.add_edge(Edge(each.owner, used, EdgeType.USES_TYPE, 1.0, {"context": "field"}))
    declares = {(each.place.file, each.place.line, each.place.column) for each in declared}
    for (path, line, column), leads in answers.places.items():
        if path not in trees or not leads:
            continue
        name = trees[path].descendant_for_point_range((line - 1, column), (line - 1, column))
        if name is None or name.type != "identifier":
            continue
        targets, sure = {target for d in leads if (target := _target(graph, above, d)) is not None}, True
        if (classes_there := answers.several.get((path, _receiver(name)))) is not None:  # the index names the field of one of them
            fields = [each and field_of(classes._lineage(class_id(each)), one_line(name)) for each in classes_there]
            targets, sure = {above.get(found, found) for found in fields if found}, None not in classes_there
        if not targets:
            continue
        use = _use(name)
        if use.writes and any(_is_statement_of(graph, target, path, line) for target in targets):
            continue  # so does the statement that a module's name has as its own
        if (path, line, column) in declares and not any(target != _own(d) for target in targets for d in leads):
            continue  # the declaration itself stands on the symbol
        source = _caller(graph, path, name)
        for target in targets:
            constant = target.endswith(f":{NodeKind.CONSTANT}")
            if use.reads:
                link(source, target, EdgeType.REFERENCES if constant else EdgeType.READS, line, sure=sure and len(targets) == 1)
            if use.writes:
                link(source, target, EdgeType.WRITES, line, use.value, sure and len(targets) == 1)
    for path, node, leads in _built(trees, answers):
        made = {class_id(d): answers.constructor(d) if node.type == "call" else answers.pattern(d) for d in leads}
        source, kind = _caller(graph, path, node), EdgeType.WRITES if node.type == "call" else EdgeType.READS
        for owner, parameters in made.items():
            for name, part, sure in _given(node, parameters):
                if (target := field_of(classes._lineage(owner), name)) is not None:
                    value = one_line(part) if kind == EdgeType.WRITES else ""
                    link(source, target, kind, part.start_point[0] + 1, value, sure and len(made) == 1 and all(d.everywhere for d in leads))
    for (source, target, kind), (lines, values, certain) in links.items():
        meta: dict[str, object] = {"resolution_tier": TIER, "language": "python", "lines": sorted(lines), "call_line": min(lines)}
        if kind == EdgeType.WRITES:
            meta["values"] = [list(value) for value in sorted(values)]
        graph.add_edge(Edge(source, target, kind, 1.0 if certain else MAY_RUN, meta))
    return len(links)


def _built(trees: Mapping[str, SyntaxNode], answers: PythonAnswers) -> Iterator[tuple[str, SyntaxNode, Sequence[Declaration]]]:
    """The calls of a class whose constructor Python makes, and the patterns ``case Row(...)``, each with the classes it can be."""

    def has_made(leads: Sequence[Declaration]) -> bool:
        return any(answers.constructor(d) for d in leads)

    for (path, (line, column, end_line, end_column)), leads in answers.calls.items():
        if path in trees and has_made(leads):
            node = trees[path].descendant_for_point_range((line - 1, column), (end_line - 1, end_column))
            if node is not None and node.type == "call":
                yield path, node, leads
    for (path, line, column), leads in answers.places.items():
        if path not in trees or not leads:
            continue
        name = trees[path].descendant_for_point_range((line - 1, column), (line - 1, column))
        whole = name.parent if name is not None and name.parent is not None and name.parent.type in ("attribute", "dotted_name") else name
        if name is None or whole is None or whole.parent is None or (whole != name and name != whole.named_children[-1]):
            continue
        around = whole.parent
        (first, start), (last, end) = around.start_point, around.end_point
        if around.type == "class_pattern" and whole == around.named_children[0]:
            yield path, around, leads
        elif around.type == "call" and around.child_by_field_name("function") == whole and has_made(leads):
            if (path, (first + 1, start, last + 1, end)) not in answers.calls:  # the other report did not resolve it
                yield path, around, leads


def _given(node: SyntaxNode, parameters: Sequence[tuple[str, bool]]) -> Iterator[tuple[str, SyntaxNode, bool]]:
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


def _is_statement_of(graph: KnowledgeGraph, node_id: str, path: str, line: int) -> bool:
    node = graph.get_node(node_id)
    if node is None or node.kind != NodeKind.CONSTANT or node.file_path != path:
        return False
    return (node.start_line or 0) <= line <= (node.end_line or 0)


def _receiver(name: SyntaxNode) -> Span:
    """The place of ``x`` for the name in ``x.name``; that of the name itself for any other."""
    whole = name.parent
    node = whole.child_by_field_name("object") if whole is not None and whole.type == "attribute" else None
    if node is None or whole is None or whole.child_by_field_name("attribute") != name:
        node = name
    while node.type == "parenthesized_expression":
        node = node.named_children[0]
    (line, column), (end_line, end_column) = node.start_point, node.end_point
    return line + 1, column, end_line + 1, end_column


def _own(declared: Declaration) -> str:
    return f"{declared.file}:{declared.qualified}:{NodeKind.FIELD}"


def _target(graph: KnowledgeGraph, above: dict[str, str], declared: Declaration) -> str | None:
    """The field or constant of the graph that a declaration is."""
    own = _own(declared)
    ids = (above.get(own, own), f"{declared.file}:{declared.qualified}:{NodeKind.CONSTANT}")
    return next((node_id for node_id in ids if graph.get_node(node_id) is not None), None)


def _declaration(graph: KnowledgeGraph, tree: SyntaxNode, place: Declaration) -> _Declared | None:
    """A variable of a class with the statement that names it first; None for one of a module."""
    owner, _, name = place.qualified.rpartition(".")
    owner_id = f"{place.file}:{owner}:{NodeKind.CLASS}"
    node = tree.descendant_for_point_range((place.line - 1, place.column), (place.line - 1, place.column))
    if not owner or node is None or graph.get_node(owner_id) is None:
        return None
    statement = node
    while statement.parent is not None and statement.type not in ("assignment", "augmented_assignment", "block", "module"):
        statement = statement.parent
    in_body = node.parent is None or node.parent.type != "attribute"
    return _Declared(place, owner_id, name, in_body, statement if statement.type.endswith("assignment") else node)


def _field(declared: _Declared, node_id: str) -> Node:
    statement = declared.statement
    meta: dict[str, object] = {"owner": declared.owner}
    if written := _type(statement):
        meta["type"] = written
    if default := _default(statement):
        meta["default"] = default
    return Node(
        id=node_id, name=declared.name, kind=NodeKind.FIELD, file_path=declared.place.file, start_line=statement.start_point[0] + 1,
        end_line=statement.end_point[0] + 1, qualified_name=declared.place.qualified, source=one_line(statement), metadata=meta,
    )  # fmt: skip


def _type(statement: SyntaxNode) -> str:
    return one_line(statement.child_by_field_name("type"))


def _default(statement: SyntaxNode) -> str:
    return one_line(statement.child_by_field_name("right"))


#: The statements that set a name, with the field that holds the target and the one that holds what it gets.
_SETS = {
    "assignment": ("left", "right"), "for_statement": ("left", "right"), "for_in_clause": ("left", "right"),
    "named_expression": ("name", "value"), "keyword_argument": ("name", "value"),
}  # fmt: skip
_GROUPS = frozenset({"pattern_list", "tuple_pattern", "list_pattern", "list_splat_pattern", "as_pattern_target"})
#: ``del t.a, t.b``, ``del (t.a, [t.b])``: each of them is deleted.
_LISTS = frozenset({"expression_list", "tuple", "list", "parenthesized_expression"})


def _use(name: SyntaxNode) -> _Use:
    """Whether the place takes the value or sets it, and to what."""
    parent = name.parent
    node = parent if parent is not None and parent.type == "attribute" and parent.child_by_field_name("attribute") == name else name
    above = node.parent
    while above is not None and above.type in _GROUPS:
        node, above = above, above.parent
    if above is None:
        return _Use(True, False)
    deleted: SyntaxNode | None = above
    while deleted is not None and deleted.type in _LISTS:
        deleted = deleted.parent
    if deleted is not None and deleted.type == "delete_statement":
        return _Use(False, True, "del")
    if above.type == "augmented_assignment" and above.child_by_field_name("left") == node:
        return _Use(True, True, f"{one_line(above.child_by_field_name('operator'))} {one_line(above.child_by_field_name('right'))}")
    if above.type == "as_pattern" and above.child_by_field_name("alias") == node:
        return _Use(False, True, one_line(above.named_children[0]))
    if above.type in _SETS and above.child_by_field_name(_SETS[above.type][0]) == node:
        value = one_line(above.child_by_field_name(_SETS[above.type][1]))
        return _Use(False, bool(value), value)  # ``x: int`` alone sets nothing
    return _Use(True, False)


def _caller(graph: KnowledgeGraph, path: str, node: SyntaxNode) -> str:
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


def one_line(node: SyntaxNode | None, longest: int = 400) -> str:
    """The text of a syntax node as it is written, at most ``longest`` characters of it. Only a line break between its parts becomes a
    space: what stands in quotes stays, letter by letter."""
    if node is None or node.text is None:
        return ""
    found, at = b"", 0
    for start, end in sorted(_strings_in(node)):
        found += _LINE_BREAK.sub(b" ", node.text[at:start]) + node.text[start:end]
        at = end
    return (found + _LINE_BREAK.sub(b" ", node.text[at:])).decode("utf-8", errors="replace").strip()[:longest]


_LINE_BREAK = re.compile(rb"\s*\n\s*")


def _strings_in(node: SyntaxNode) -> list[tuple[int, int]]:
    """Where in the text of a node its strings stand: from byte, to byte."""
    found: list[tuple[int, int]] = []
    todo = [node]
    while todo:
        part = todo.pop()
        if part.type == "string":
            found.append((part.start_byte - node.start_byte, part.end_byte - node.start_byte))
        else:
            todo.extend(part.children)
    return found
