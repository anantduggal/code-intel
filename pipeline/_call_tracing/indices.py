"""Call tracing: indices."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING

from code_intel.constants import PYTHON_EXTENSIONS, EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node, is_nested_def
from pipeline.py_imports import bound_by_record, import_bindings

if TYPE_CHECKING:
    from pipeline._call_tracing.model import _Exact


def _build_same_file_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (file_path, symbol_name) -> node_id for same-file resolution.

    Only module-scope names are indexed: a bare call ``foo()`` can bind to a
    module-level function or class, never to a method (``Cls.foo`` is only
    reachable through an attribute, e.g. ``self.foo()``).

    A class in a class body (``Cart.Item``) is named bare only from that body, for an annotation say. It stands for its
    name when the file has no other: never over a module-level definition, and not at all when two classes of the
    file each hold one (``Meta``), where any choice would be a guess that depends on the graph's order.
    """
    index: dict[tuple[str, str], str] = {}
    inner: dict[tuple[str, str], str | None] = {}
    for node in graph.iter_nodes():
        if node.kind not in (NodeKind.FUNCTION, NodeKind.CLASS) or "." in node.name or (node.metadata or {}).get("nested_in"):
            continue
        key = (node.file_path, node.name)
        if is_nested_def(node.id, node.kind):
            inner[key] = None if key in inner else node.id
        else:
            index[key] = node.id
    for key, node_id in inner.items():
        if node_id is not None:
            index.setdefault(key, node_id)
    return index


def _build_import_name_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (file_path, local_name) -> target_node_id from IMPORTS edges.

    For 'from X import Y': local_name is Y (or alias if aliased).
    For 'import X.Y.Z as W': local_name is W.
    For 'import X.Y.Z': X, X.Y and X.Y.Z, bound to their packages and the module (see ``_module_bindings``).

    A function's own (``deferred``) imports count in that function alone (``_OwnImports``).
    """
    index: dict[tuple[str, str], str] = {}
    bound_at: dict[tuple[str, str], tuple[int, str]] = {}
    file_nodes = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE]
    files = {n.file_path: n.id for n in file_nodes}
    lines = {
        (n.file_path, rec.get("dot_count") or 0, rec.get("module_path") or "", name): rec.get("line", 0)
        for n in file_nodes
        for rec in (n.metadata or {}).get("py_imports") or ()
        if not rec.get("deferred")
        for name in bound_by_record(rec)
    }
    for edge in import_edges(graph):
        # source_id format: "{file_path}:{filename}:File"
        source_parts = edge.source_id.rsplit(":", 2)
        for local_name, target in import_bindings(edge, files) if len(source_parts) == 3 else ():
            key = (source_parts[0], local_name)
            if not edge.metadata.get("deferred"):  # the later statement binds the name; between branches none is picked (see _Ways)
                at = (_import_line(lines, key, edge), target)
                if at >= bound_at.get(key, at):
                    index[key], bound_at[key] = target, at
    return index


def import_edges(graph: KnowledgeGraph) -> Iterator[Edge]:
    """The IMPORTS edges, with every way a file imports one target (``import Box`` and ``import Box as Default``): a stored
    graph holds one edge for each target, and the File node the others (``imported_twice``)."""
    yield from graph.get_edges(edge_type=EdgeType.IMPORTS)
    for node in graph.iter_nodes():
        for target, way in (node.metadata or {}).get("imported_twice") or () if node.kind == NodeKind.FILE else ():
            yield Edge(source_id=node.id, target_id=target, type=EdgeType.IMPORTS, metadata=way)


def _import_line(lines: dict[tuple[str, int, str, str], int], key: tuple[str, str], edge: Edge) -> int:
    """The line of the statement whose IMPORTS edge binds ``key`` (file, name); ``from . import x`` is recorded without
    a module path."""
    path, name = key
    dots = edge.metadata.get("dots", 1) if edge.metadata.get("import_style") == "relative" else 0
    return lines.get((path, dots, edge.metadata.get("import_path") or "", name), lines.get((path, dots, "", name), 0))


def import_bound_names(file_node: Node) -> frozenset[str]:
    """Names the file binds at module scope by an import statement (internal or external). A bare call of one is never
    matched by name elsewhere (tier 4), so a definition of that name added or removed in another file changes nothing
    here (pipeline/name_cascade.py)."""
    recs = (file_node.metadata or {}).get("py_imports") or ()
    names = {n for rec in recs if not (rec.get("deferred") or rec.get("is_star")) for n in bound_by_record(rec)}
    names.discard("")
    return frozenset(names)


def names_imported_by_file(graph: KnowledgeGraph) -> dict[str, frozenset[str]]:
    """file_path -> names bound at module scope by an import statement (internal or external)."""
    out: dict[str, frozenset[str]] = {}
    for node in graph.iter_nodes():
        if node.kind != NodeKind.FILE or not node.metadata:
            continue
        names = import_bound_names(node)
        if names:
            out[node.file_path] = names
    return out


def _build_class_method_index(
    graph: KnowledgeGraph,
) -> dict[tuple[str, str], str]:
    """Build (class_id, method_name) -> method_node_id from DEFINES edges."""
    index: dict[tuple[str, str], str] = {}
    for edge in graph.get_edges(edge_type=EdgeType.DEFINES):
        target = graph.get_node(edge.target_id)
        if target and target.kind == NodeKind.METHOD:
            index[(edge.source_id, target.name)] = target.id
    return index


def _build_name_to_nodes_index(
    graph: KnowledgeGraph,
) -> dict[str, list[Node]]:
    """Build symbol_name -> [Node] for tier 4 global fuzzy matching.

    Tier 4 only resolves simple (bare-name) calls, which can never reach a
    method, so methods are not candidates. Nor can they reach a def nested in
    another def from outside it: click's termui ``_getchar(echo)`` (a module
    global) was name-matched to ``CliRunner.isolation._getchar``, the repo's only
    *def* of that name, once nested defs became nodes (Jedi: DISAGREE). Nor can a Python call reach another
    language's definition: a builtin ``TimeoutError(...)`` is not the TS ``class TimeoutError``. Nor one in a program without an
    ending, which no import can name.
    """
    index: dict[str, list[Node]] = {}
    for node in graph.iter_nodes():
        if (
            node.kind in (NodeKind.FUNCTION, NodeKind.CLASS)
            and "." not in node.name
            and not (node.metadata or {}).get("nested_in")
            and node.file_path.endswith(PYTHON_EXTENSIONS)
        ):
            index.setdefault(node.name, []).append(node)
    return index


def _module_member(
    module_id: str,
    name: str,
    same_file_index: dict[tuple[str, str], str],
    import_name_index: Mapping[tuple[str, str], str],
) -> str | None:
    """What ``m.<name>`` is, ``module_id`` being module m's File node: a top-level def or class of m, else a name m
    imports (a re-export: ``from .core import Option`` in a package's ``__init__.py``). A submodule, or a
    ``module_id`` that is not a module, -> None."""
    if not module_id.endswith(f":{NodeKind.FILE}"):
        return None
    module_file = module_id.rsplit(":", 2)[0]
    member = same_file_index.get((module_file, name)) or import_name_index.get((module_file, name))
    return member if member is not None and not member.endswith(f":{NodeKind.FILE}") else None


def _unless_its_own(found: _Exact, on: _Exact, owner: str, member: str) -> _Exact:
    """``found`` for what a member gives, where ``on`` tells of the object that is asked: one of a class below ``owner`` can have
    another member of the name."""
    return None if found is None else found | ({(owner, member)} if on is None else on)
