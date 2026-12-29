"""Create USES_TYPE edges from Python's type annotations.

Pipeline stage: takes a KnowledgeGraph enriched with IMPORTS edges (Phase 4), re-parses source files with tree-sitter to find each type
that is written, resolves the names in it to target nodes through pipeline.type_names (as heritage resolves base classes), and creates
USES_TYPE edges from the symbol that writes it.

Edge semantics:
  - metadata {"context": ...}: "param" and "return" of a function, "field" of a class, "variable" of a function or a file
  - One edge for each place where a type is written, with that place (``call_at``); storage joins them
  - Generic types unwrapped: Optional[X] -> X, Union[X, Y] -> X, Y
  - Builtin types skipped (str, int, float, bool, bytes, None, Any, type)
"""

from __future__ import annotations

import functools
import logging
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Parser, Query
from tree_sitter import Node as SyntaxNode

from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.languages.of_file import is_python
from pipeline.parse_cache import cached_parse
from pipeline.source import Places, read_source
from pipeline.symbol_table import SymbolTable
from pipeline.syntax_search import captures
from pipeline.type_names import TypeNames

logger = logging.getLogger(__name__)

PY_LANGUAGE = Language(tree_sitter_python.language())

Wrapper = Callable[[str], str | None]  # `TypeNames.wrapper` for one file
_At = tuple[int, int]  # row from 0, column in bytes


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def analyze_types(
    graph: KnowledgeGraph,
    symbol_table: SymbolTable,
    repo_path: Path,
    changed_files: set[str] | None = None,
) -> KnowledgeGraph:
    """Create USES_TYPE edges from what is written with a type: a function's parameters and result, a class's fields, and the annotated
    variables of a function or a file. ``context`` in the edge's metadata says which: param, return, field or variable.

    Args:
        graph: KnowledgeGraph with nodes + IMPORTS edges from Phases 2-4.
        symbol_table: SymbolTable mapping qualified_name -> Node.
        repo_path: Absolute path to the repository root.
        changed_files: If provided, only create edges for what stands in these files.
            Unchanged files' type edges are preserved from the previous build.

    Returns:
        The same KnowledgeGraph enriched with USES_TYPE edges.
    """
    # Resolution reads the whole graph: a type can be defined anywhere
    names = TypeNames(graph, repo_path)
    written: dict[str, dict[_Place, list[tuple[str, Any]]]] = {}
    places: dict[str, Places] = {}
    parser = Parser(PY_LANGUAGE)
    uses_type_count = 0

    for node in list(graph.iter_nodes()):  # snapshot: loop creates ExternalModule nodes
        if node.kind not in _WRITE_TYPES or not is_python(node):  # annotations are read with the Python grammar only
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue
        if node.file_path not in written:
            written[node.file_path] = _written_types(node.file_path, repo_path, parser)
            if written[node.file_path]:
                places[node.file_path] = Places(read_source(repo_path / node.file_path))
        path = node.id.removeprefix(f"{node.file_path}:").rpartition(":")[0]
        place = None if node.kind == NodeKind.FILE else (path, node.kind == NodeKind.CLASS)
        links: dict[tuple[str, str, _At], float] = {}  # (target_id, context, its place) -> the surest of the ways there
        for context, type_node in written[node.file_path].get(place, ()):
            if context == "cast" and not names.is_cast(
                _dotted_name(type_node.parent.parent.child_by_field_name("function")), node.file_path
            ):
                continue
            for target_id, confidence, at in _named(names, node, type_node, inside=context in _IN_A_BODY):
                if target_id != node.id:
                    links[target_id, context, at] = max(confidence, links.get((target_id, context, at), 0.0))
        for (target_id, context, at), confidence in links.items():
            where = {"context": context, "call_at": places[node.file_path].at(*at)}
            graph.add_edge(Edge(node.id, target_id, EdgeType.USES_TYPE, confidence, where))
        uses_type_count += len(links)

    names.record_sources()
    logger.info("Type analysis complete: %d USES_TYPE edges created", uses_type_count)

    return graph


def _named(names: TypeNames, user: Node, type_node: SyntaxNode, *, inside: bool) -> Iterator[tuple[str, float, _At]]:
    """What a type names where ``user`` writes it, and what is behind each variable in it: ``Order`` and ``Item`` for ``Reply | None`` after
    ``Reply = Order | Item``. Each with the place of the name that leads there. ``inside``: its body writes it, no header."""
    for written, at in _names_written(type_node, functools.partial(names.wrapper, file_path=user.file_path)):
        followed: set[tuple[str, str]] = set()
        todo = [(user, written, True)]
        while todo:
            reader, name, sure = todo.pop(0)
            here = inside and reader is user
            found = names.resolve(name, reader, inside=here)
            if not found and "." in name:  # ``*args: P.args`` is written with ``P``
                found = names.resolve(name.rpartition(".")[0], reader, inside=here)
            for target, confidence in found.items():
                yield target, confidence if sure else min(confidence, MAY_RUN), at
            module, there, types, once = names.behind(name, reader.file_path) or ("", "", [], True)
            if types and (module, there) not in followed:
                followed.add((module, there))
                module_scope = Node(id=f"{module}:{there}:{NodeKind.CONSTANT}", name=there, kind=NodeKind.CONSTANT, file_path=module)
                wrapper = functools.partial(names.wrapper, file_path=module)
                todo += [(module_scope, inner, sure and once) for each in types for inner, _ in _names_written(each, wrapper)]


# ---------------------------------------------------------------------------
# What is written with a type
# ---------------------------------------------------------------------------

_WRITE_TYPES = frozenset({NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.FILE})
#: A definition's names from the outside in, ``Order.send``, and whether it is a class: those of one name (``@overload``, one in each branch of
#: an ``if``, a property and its setter) are one symbol of the graph. None for the file itself.
_Place = tuple[str, bool] | None
_IN_A_BODY = ("variable", "field", "cast")  # what is written there; a parameter and a result stand in a header
_TYPED = (
    "(assignment type: (type) @variable) (function_definition return_type: (type) @return)"
    " (parameters [(typed_parameter type: (type) @param) (typed_default_parameter type: (type) @param)])"
)
#: ``cast("Order", x)``: without quotes the type is a name that is read, as any argument is.
_CAST = "(call arguments: (argument_list . (string) @cast))"


@functools.cache
def _typed_query(casts: bool) -> Query:
    return Query(PY_LANGUAGE, _TYPED + _CAST if casts else _TYPED)


def _written_types(file_path: str, repo_path: Path, parser: Parser) -> dict[_Place, list[tuple[str, Any]]]:
    """Each definition of a file, and the file itself -> what it writes with a type: (context, the type), in source order."""
    try:
        source = read_source(repo_path / file_path)
    except OSError:
        return {}
    root = cached_parse(parser, source).root_node
    if root.has_error:
        return {}
    found: dict[_Place, list[tuple[str, Any]]] = {}
    groups = captures(_typed_query(casts=b"cast" in source), root)
    for context, type_node in sorted(((c, n) for c, nodes in groups.items() for n in nodes), key=lambda each: each[1].start_byte):
        owner = _definition_around(type_node.parent)
        kind = "field" if context == "variable" and owner is not None and owner.type == "class_definition" else context
        found.setdefault(_place(owner), []).append((kind, type_node))
    return found


def _definition_around(node: Any) -> Any | None:
    """The function or class that a node belongs to; None: the file."""
    while node is not None and node.type not in ("function_definition", "class_definition"):
        node = node.parent
    return node


def _place(definition: Any | None) -> _Place:
    if definition is None:
        return None
    names, around = list[str](), definition
    while around is not None:
        name = around.child_by_field_name("name")
        if name is None:
            return None
        names.append(name.text.decode("utf-8", errors="replace"))
        around = _definition_around(around.parent)
    return ".".join(reversed(names)), definition.type == "class_definition"


# ---------------------------------------------------------------------------
# Type annotation extraction
# ---------------------------------------------------------------------------


def _names_written(type_node: Any, wrapper: Wrapper) -> list[tuple[str, _At]]:
    """The names a type is written with and where the last part of each stands, but for the wrappers around them: ``Order`` and
    ``shop.Item`` of ``t.Optional["Order | shop.Item"]``. What stands in quotes is read as the type it is; the arguments of ``Literal`` are values, and
    those of ``Annotated`` behind the first are remarks. ``wrapper``: what a name is in the language of types, by the file's imports."""
    found: list[tuple[str, _At]] = []
    todo: list[tuple[Any, tuple[_Quoted, ...]]] = [(type_node, ())]
    while todo:
        node, quotes = todo.pop(0)
        if node is None or node.type == "call":
            continue
        name = _dotted_name(node)
        if name is not None:
            if wrapper(name) is None:
                at = (node.child_by_field_name("attribute") or node).start_point
                for quoted in reversed(quotes):
                    at = quoted.in_what_holds_it(at)
                found.append((name, at))
        elif node.type == "string":
            if len(quotes) < _QUOTES:  # a quoted type can hold another
                quoted = _Quoted(node)
                todo.append((quoted.type(), (*quotes, quoted)))
        elif node.type in ("generic_type", "subscript"):
            head, *arguments = node.named_children
            if len(arguments) == 1 and arguments[0].type == "type_parameter":
                arguments = arguments[0].named_children
            special = wrapper(_dotted_name(head) or "")
            todo += [(each, quotes) for each in (head, *(arguments[: _TYPES_IN.get(special or "")]))]
        else:
            todo += [(child, quotes) for child in node.named_children]
    return found


_QUOTES = 3
_READ_AS = b"x: "
#: How many of its arguments are types, where not all are.
_TYPES_IN = {"Literal": 0, "Annotated": 1}


def _dotted_name(node: Any) -> str | None:
    """``Order``, ``shop.Order``; None for any other expression."""
    if node.type == "identifier":
        return node.text.decode("utf-8", errors="replace")
    if node.type != "attribute":
        return None
    before, last = _dotted_name(node.child_by_field_name("object")), node.child_by_field_name("attribute")
    return f"{before}.{last.text.decode('utf-8', errors='replace')}" if before is not None else None


class _Quoted:
    """A string in an annotation, which is a type."""

    def __init__(self, string: Any) -> None:
        parts = [child for child in string.named_children if child.type == "string_content"]
        self.text = b"".join(part.text for part in parts)
        self.begins: _At = parts[0].start_point if parts else string.start_point

    def type(self) -> Any | None:
        one_line = re.sub(rb"\s", b" ", self.text)  # each byte where it was
        statement = Parser(PY_LANGUAGE).parse(_READ_AS + one_line).root_node
        if statement.has_error or statement.named_child_count != 1:
            return None
        return statement.named_children[0].named_children[0].child_by_field_name("type")

    def in_what_holds_it(self, at: _At) -> _At:
        """Where a place in the type stands in the text around the string."""
        before = self.text[: at[1] - len(_READ_AS)]
        (row, column), rows = self.begins, before.count(b"\n")
        return (row + rows, len(before) - before.rfind(b"\n") - 1) if rows else (row, column + len(before))
