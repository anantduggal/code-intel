"""Python's fields, and who reads and who sets them, a constant too (docs: fields and constants in the graph).

Whose field a name is, a type checker says (``PythonAnswers``); without one there are none. What the place does with it, and in which
function, is read from the syntax tree.
"""

from __future__ import annotations

import functools
from collections import defaultdict
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path

from tree_sitter import Node as SyntaxNode
from tree_sitter import Parser

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from pipeline.call_tracer import PY_LANGUAGE, class_resolver
from pipeline.checker import Declaration, Span
from pipeline.languages.python_checker import PythonAnswers
from pipeline.parse_cache import cached_parse
from pipeline.py_field_links import (
    Declared,
    FieldLinks,
    Fields,
    declared_in,
    given_to_fields,
    one_line,
    use_of,
    user_of,
    where,
    written_type,
)
from pipeline.source import Places, read_source


def add_fields(graph: KnowledgeGraph, root: Path, answers: PythonAnswers, files: Iterable[str]) -> int:
    """The fields that ``files`` declare and the links of their code to fields and constants. Returns the number of links."""
    asked = set(files)
    trees = {path: cached_parse(Parser(PY_LANGUAGE), read_source(root / path)).root_node for path in sorted(asked)}
    classes = class_resolver(graph, root)
    by_place = {(d.file, d.line, d.column): _declaration(graph, trees[d.file], d) for d in answers.variables if d.file in trees}
    owners: dict[str, dict[int, str]] = defaultdict(dict)
    for node in graph.iter_nodes():
        if node.kind == NodeKind.CLASS and node.start_line is not None:
            owners[node.file_path][node.start_line] = node.id

    # The index can name an assignment that a def replaces, or the def that an assignment replaces.
    body = {
        (each.owner, each.name): each
        for path in sorted(trees.keys() & owners.keys())
        for each in declared_in(path, owners[path], classes._defs(path), body_only=True)
        if classes.lookup(each.owner, each.name) is not None
    }
    for place, each in by_place.items():
        if each is not None and each.in_body and classes.lookup(each.owner, each.name) is not None:
            by_place[place] = body.get((each.owner, each.name))
    for each in body.values():
        by_place[(each.file, each.line, each.column)] = each
    declared = list(dict.fromkeys(each for each in by_place.values() if each is not None))

    def class_id(found: Declaration) -> str:
        """By its full name, or by its place: the calls report gives no other for a class in a function."""
        return f"{found.file}:{found.qualified}:{NodeKind.CLASS}" if found.qualified else owners.get(found.file, {}).get(found.line, "")

    links, fields = FieldLinks(), Fields(graph, classes._lineage, asked)
    places = functools.cache(lambda path: Places(read_source(root / path)))
    above = fields.declare(declared, links, places)
    for each in declared:
        if f"{each.file}:{each.qualified}:{NodeKind.FIELD}" not in above and (written := written_type(each.statement)):
            for used in sorted(classes.type_classes(written, each.file)):
                graph.add_edge(Edge(each.owner, used, EdgeType.USES_TYPE, 1.0, {"context": "field"}))
    declares = {place for place, each in by_place.items() if each is None or each.in_body}  # a method that names a field first sets it
    for (path, line, column), leads in answers.places.items():
        if path not in trees or not leads:
            continue
        name = trees[path].descendant_for_point_range((line - 1, column), (line - 1, column))
        if name is None or name.type != "identifier":
            continue
        targets, sure = {target for d in leads if (target := _target(graph, above, d)) is not None}, True
        if (classes_there := answers.several.get((path, _receiver(name)))) is not None:  # the index names the field of one of them
            there = [each and fields.of(classes._lineage(class_id(each)), one_line(name)) for each in classes_there]
            targets, sure = {above.get(found, found) for found in there if found}, None not in classes_there
        if not targets:
            continue
        use = use_of(name)
        if use.writes and any(_is_statement_of(graph, target, path, line) for target in targets):
            continue  # so does the statement that a module's name has as its own
        if (path, line, column) in declares and not any(target != _own(d) for target in targets for d in leads):
            continue  # the declaration itself stands on the symbol
        source = user_of(graph, path, name)
        at = where(places(path), name, name)
        for target in targets:
            constant = target.endswith(f":{NodeKind.CONSTANT}")
            if use.reads:
                links.add(source, target, EdgeType.REFERENCES if constant else EdgeType.READS, at, sure=sure and len(targets) == 1)
            if use.writes:
                links.add(source, target, EdgeType.WRITES, at, use.value, sure and len(targets) == 1)
    for path, node, leads in _built(trees, answers):
        made = {class_id(d): answers.constructor(d) if node.type == "call" else answers.pattern(d) for d in leads}
        source, kind = user_of(graph, path, node), EdgeType.WRITES if node.type == "call" else EdgeType.READS
        for owner, parameters in made.items():
            for name, part, sure in given_to_fields(node, parameters):
                if (target := fields.of(classes._lineage(owner), name)) is not None:
                    value = one_line(part) if kind == EdgeType.WRITES else ""
                    at = where(places(path), part.named_children[0] if part.type == "keyword_pattern" else None, part)
                    links.add(source, target, kind, at, value, sure and len(made) == 1 and all(d.everywhere for d in leads))
    return links.into(graph)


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


def _declaration(graph: KnowledgeGraph, tree: SyntaxNode, place: Declaration) -> Declared | None:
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
    named = statement if statement.type.endswith("assignment") else node
    return Declared(place.file, place.line, place.column, place.qualified, owner_id, name, in_body, named)
