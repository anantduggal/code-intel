"""Go and C in one project: what a Go file with ``import "C"`` says in C (https://pkg.go.dev/cmd/cgo).

The comment right above ``import "C"`` is C code, which cgo compiles as a file of its own in the folder of the Go file; ``C.name`` in the
Go code means what ``name`` means there. So such a Go file is one more C file for the C plug-in (cfamily.py): with the path and the lines
of the Go file, and nothing in it but that comment. The plug-in's own rules lead from there: the file itself, what its ``#include``
lines bring, then what a linker finds in the other C and C++ files. cgo's flags (``#cgo CFLAGS: -I${SRCDIR}/include``) are not read: an
include finds its header anywhere in the repository.

The other way round C code calls a Go function that has ``//export name`` above it, which the Go plug-in says of it.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.languages.engine import text, written_at
from pipeline.languages.go_parse import go_grammar, in_scope, parse_go
from pipeline.scan import read_file
from pipeline.source import read_source

if TYPE_CHECKING:
    from tree_sitter import Node as SyntaxNode

    from pipeline.languages.cfamily_emit import ParsedFile

IMPORTED = "C"  # the path that a Go file imports
_OF_C = frozenset({"c", "cpp"})
LANGUAGES = _OF_C | {"go"}  # that an update may have to do together, see `binds`
_IMPORTS_C = re.compile(rb'(?m)^[ \t]*(?:import[ \t]+)?"C"')
_EXPORT = re.compile(rb"(?m)^//export[ \t]+(\w+)")
_FLAGS = re.compile(rb"(?m)^[ \t]*#cgo[ \t][^\n]*")
_NOT_A_NEWLINE = re.compile(rb"[^\n]")


@dataclass(frozen=True)
class Use:
    """``C.name`` in Go code."""

    name: str
    line: int
    column: int
    called: bool


@dataclass
class GoSide:
    """What a Go file with ``import "C"`` holds for C."""

    c_text: bytes  # the comment above the import, each character at its place in the file; blank everywhere else
    uses: list[Use] = field(default_factory=list)


def binds(graph: KnowledgeGraph, root: Path, changed: Iterable[str], c_or_settings: bool) -> bool:
    """Whether an update has to do Go and C together: a changed Go file imports C, now or in the ``graph``; or some Go file does, and C code
    changed or the settings of one of them. After any other edit of Go code what C has in Go files is as it was (:func:`take_over`)."""
    if c_or_settings and graph.get_node(f"<external>:{IMPORTED}:{NodeKind.EXTERNAL_MODULE}") is not None:
        return True
    return any(_imports_c(graph, path) or _IMPORTS_C.search(read_file(root, path) or b"") for path in changed if path.endswith(".go"))


def _imports_c(graph: KnowledgeGraph, path: str) -> bool:
    node = graph.get_node(f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}")
    return node is not None and bool((node.metadata or {}).get("imports_c"))


def language_of(edge: Edge, target: Node | None) -> str | None:
    """The language that a link was made for; one that defines something has that of its target."""
    said = (edge.metadata or {}).get("language")
    return said if said is not None or target is None else (target.metadata or {}).get("language")


def take_over(before: KnowledgeGraph, graph: KnowledgeGraph) -> None:
    """Put into a ``graph`` with Go done anew what C has in its Go files: the definitions in their comments with their links, the links of Go
    code to C, and what these say of the Go function around them. ``before``: the same Go files in the last build."""
    for node in before.iter_nodes():
        if not _is_go(node):
            graph.add_node(node)
    kept: dict[str, set[str]] = defaultdict(set)
    for edge in before.iter_edges():
        if language_of(edge, before.get_node(edge.target_id)) in _OF_C:
            graph.add_edge(edge)
            if edge.type == EdgeType.REFERENCES:
                kept[edge.source_id].add(edge.target_id)
    _keep_alive(graph, kept)


def read(source: bytes) -> GoSide:
    root = parse_go(go_grammar(), source).root_node
    side = GoSide(_c_text(root, source))
    for node, blocks in in_scope(root, source):
        if node.type in ("selector_expression", "qualified_type"):
            holder, name = node.named_children[0], node.named_children[-1]
            if text(holder, source) == IMPORTED and holder != name and not any(IMPORTED in block for block in blocks[1:]):
                call = node.parent
                called = call is not None and call.type == "call_expression" and call.child_by_field_name("function") == node
                line, column = written_at(name, source)
                side.uses.append(Use(text(name, source), line, column, called))
    return side


def _c_text(root: SyntaxNode, source: bytes) -> bytes:
    """The comments right above each import of C, without what makes them comments for Go, and without cgo's flags."""
    out = bytearray(_NOT_A_NEWLINE.sub(b" ", source))
    for comment in (comment for spec in _specs_of_c(root, source) for comment in _above(spec)):
        start, end = (
            comment.start_byte + 2,
            comment.end_byte - (2 if source[comment.start_byte + 1 : comment.start_byte + 2] == b"*" else 0),
        )
        out[start:end] = source[start:end]
    return _FLAGS.sub(lambda flags: b" " * len(flags.group()), bytes(out))


def _specs_of_c(root: SyntaxNode, source: bytes) -> Iterator[SyntaxNode]:
    """What the comment stands above: the import statement, or the line of a list of imports."""
    for decl in (node for node in root.named_children if node.type == "import_declaration"):
        for child in decl.named_children:
            listed = child.type == "import_spec_list"
            for spec in child.named_children if listed else (child,):
                path = spec.child_by_field_name("path") if spec.type == "import_spec" else None
                if path is not None and text(path, source).strip('"`') == IMPORTED:
                    yield spec if listed and _above(spec) else decl


def _above(node: SyntaxNode) -> list[SyntaxNode]:
    """The comments that end on the line before a node, and those that go on above them."""
    found: list[SyntaxNode] = []
    below, cur = node, node.prev_sibling
    while cur is not None and cur.type == "comment" and cur.end_point[0] + 1 == below.start_point[0]:
        found.append(cur)
        below, cur = cur, cur.prev_sibling
    return found[::-1]


def link(graph: KnowledgeGraph, sides: dict[str, GoSide], files: list[ParsedFile]) -> dict[str, int]:
    """The calls that the C code in Go files makes, and a link from the Go function around each ``C.name`` to the C function or macro that it means: CALLS where it is called, REFERENCES
    where it is handed on. Outside of a function it is the file's."""
    from pipeline.languages.cfamily_calls import CallLinker, Functions, trace_calls  # cfamily.py imports this module

    functions = Functions(graph, files, "c", also_cpp=True)
    linker, holders = CallLinker(graph, functions, "c"), _Holders(graph, sides)
    trace_calls(graph, [f for f in files if f.path in sides], "c", linker)
    kept: dict[str, set[str]] = defaultdict(set)
    for path, side in sides.items():
        for use in side.uses:
            target, rule = functions.resolve(use.name, path)
            user = holders.of(path, use.line)
            if use.called or target is None:
                linker.link(user, target, rule, path, use.line, use.name, at=[use.line, use.column])
            else:
                kept[user].add(target.id)
                metadata = {
                    "language": "c",
                    "resolution_tier": "import_resolved",
                    "source_line": use.line,
                    "places": [[use.line, use.column]],
                }
                graph.add_edge(Edge(user, target.id, EdgeType.REFERENCES, 1.0, metadata))
    _keep_alive(graph, kept)
    return dict(linker.stats)


def _keep_alive(graph: KnowledgeGraph, kept: dict[str, set[str]]) -> None:
    """A use that is no call keeps its target alive while the user is."""
    for user, targets in kept.items():
        if (node := graph.get_node(user)) is not None:
            known = (node.metadata or {}).get("dead_code_refs", ())
            node.metadata = {**(node.metadata or {}), "dead_code_refs": sorted({*known, *targets})}


class _Holders:
    """The Go function or method that a line stands in."""

    def __init__(self, graph: KnowledgeGraph, paths: Collection[str]) -> None:
        self._spans: dict[str, list[tuple[int, int, str]]] = defaultdict(list)
        for node in graph.iter_nodes():
            if node.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and node.file_path in paths and _is_go(node):
                self._spans[node.file_path].append((node.start_line or 0, node.end_line or 0, node.id))

    def of(self, path: str, line: int) -> str:
        around = [(end - start, node_id) for start, end, node_id in self._spans[path] if start <= line <= end]
        return min(around)[1] if around else f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}"


def _is_go(node: Node) -> bool:
    return (node.metadata or {}).get("language") not in _OF_C


def mark_exports(graph: KnowledgeGraph, files: Iterable[tuple[str, Path]]) -> None:
    """Say of each Go function with ``//export`` that C code can call it. ``files``: those of Go, each as the graph and as the disk has it."""
    for path, at in ((path, at) for path, at in files if _imports_c(graph, path)):
        for name in _EXPORT.findall(read_source(at)):
            node = graph.get_node(f"{path}:{name.decode()}:{NodeKind.FUNCTION}")
            if node is not None:
                node.metadata = {**(node.metadata or {}), "cgo_export": True}
