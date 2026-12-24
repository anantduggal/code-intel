from __future__ import annotations

import json
import logging
from collections.abc import Callable, Iterable
from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node, is_listed
from pipeline.scan import leads_out
from pipeline.source import read_source_text

logger = logging.getLogger(__name__)

MANIFEST_FILE = "search_manifest.json"  # of a search index, among others with the folders its files come from


# ---------------------------------------------------------------------------
# Per-NodeKind text representation builders
# ---------------------------------------------------------------------------


def _repr_function(node: Node) -> str:
    parts: list[str] = [node.name, node.file_path]
    if node.parameters:
        parts.append(node.parameters)
    if node.docstring:
        parts.append(node.docstring)
    if node.decorators:
        parts.extend(node.decorators)
    return " ".join(parts)


def _repr_class(node: Node) -> str:
    parts: list[str] = [node.name, node.file_path]
    base_classes = (node.metadata or {}).get("base_classes", [])
    if isinstance(base_classes, list) and base_classes:
        parts.append(" ".join(base_classes))
    if node.docstring:
        parts.append(node.docstring)
    if node.decorators:
        parts.extend(node.decorators)
    return " ".join(parts)


def _repr_method(node: Node) -> str:
    class_name = node.name
    if node.qualified_name:
        # qualified_name format: module.path:ClassName.method_name
        after_colon = node.qualified_name.split(":")[-1] if ":" in node.qualified_name else node.qualified_name
        parts_qn = after_colon.split(".")
        if len(parts_qn) > 1:
            class_name = ".".join(parts_qn[:-1])

    parts: list[str] = [f"{class_name}.{node.name}", node.file_path]
    if node.parameters:
        parts.append(node.parameters)
    if node.docstring:
        parts.append(node.docstring)
    return " ".join(parts)


def _repr_constant(node: Node) -> str:
    return f"{node.name} {node.file_path}"


def _repr_endpoint(node: Node) -> str:
    meta = node.metadata or {}
    parts: list[str] = [
        meta.get("http_method", ""),
        meta.get("route_path", ""),
        node.name,
        node.file_path,
    ]
    response_model = meta.get("response_model", "")
    if response_model:
        parts.append(response_model)
    return " ".join(p for p in parts if p)


def _repr_workflow(node: Node) -> str:
    meta = node.metadata or {}
    parts: list[str] = [meta.get("workflow_name", "") or node.name, node.file_path]
    business_domain = meta.get("business_domain", "")
    if business_domain:
        parts.append(business_domain)
    return " ".join(p for p in parts if p)


def _repr_activity(node: Node) -> str:
    meta = node.metadata or {}
    return f"{meta.get('activity_name', '') or node.name} {node.file_path}"


def _repr_file(node: Node) -> str:
    return node.file_path


def _repr_folder(node: Node) -> str:
    return node.file_path


def _repr_external_module(node: Node) -> str:
    return node.name


def _repr_rayserve_deployment(node: Node) -> str:
    meta = node.metadata or {}
    parts: list[str] = [node.name, node.file_path]
    route_path = meta.get("route_path", "")
    if route_path:
        parts.append(route_path)
    return " ".join(p for p in parts if p)


def _repr_community(node: Node) -> str:
    meta = node.metadata or {}
    parts: list[str] = [node.name]
    intent = meta.get("intent", "")
    if intent:
        parts.append(intent)
    top_symbols = meta.get("top_symbols", [])
    if top_symbols:
        parts.append(" ".join(top_symbols))
    directories = meta.get("directories", [])
    if directories:
        parts.append(" ".join(directories))
    return " ".join(p for p in parts if p)


def _repr_process(node: Node) -> str:
    meta = node.metadata or {}
    parts: list[str] = [node.name]
    entry_point_type = meta.get("entry_point_type", "")
    if entry_point_type:
        parts.append(entry_point_type)
    step_names = meta.get("step_names", [])
    if step_names:
        parts.append(" ".join(step_names[:20]))
    return " ".join(p for p in parts if p)


#: Type definitions (interfaces, type aliases, enums) are short, and their field / member names are what people
#: search for, so their source goes into the record, capped.
_TYPE_SOURCE_CHARS = 1000


def _repr_ts_function(node: Node) -> str:
    """Component / Hook: like a function, plus the kind word ("component", "hook")."""
    return f"{_repr_function(node)} {node.kind.value.lower()}"


def _repr_type_definition(node: Node) -> str:
    """Interface / TypeAlias / Enum: name, path, kind word, docstring, and the (short) definition itself."""
    parts: list[str] = [node.name, node.file_path, node.kind.value.lower()]
    if node.docstring:
        parts.append(node.docstring)
    if node.source:
        parts.append(node.source[:_TYPE_SOURCE_CHARS])
    return " ".join(parts)


def _repr_api_call(node: Node) -> str:
    """A client-side HTTP call: method, URL path, the calling function and its file."""
    meta = node.metadata or {}
    parts: list[str] = [
        node.name,
        meta.get("url_path", ""),
        meta.get("func_name", ""),
        node.file_path,
        "api call",
    ]
    return " ".join(p for p in parts if p)


def _repr_generic(node: Node) -> str:
    """Fallback for a kind with no tailored builder: every node stays findable by name, path and docstring."""
    parts: list[str] = [node.name, node.file_path, node.kind.value.lower()]
    if node.docstring:
        parts.append(node.docstring)
    return " ".join(p for p in parts if p)


# ---------------------------------------------------------------------------
# Dispatch table: NodeKind -> representation builder
# ---------------------------------------------------------------------------

_REPR_DISPATCH: dict[NodeKind, Callable[[Node], str]] = {
    NodeKind.FUNCTION: _repr_function,
    NodeKind.CLASS: _repr_class,
    NodeKind.METHOD: _repr_method,
    NodeKind.CONSTANT: _repr_constant,
    NodeKind.ENDPOINT: _repr_endpoint,
    NodeKind.WORKFLOW: _repr_workflow,
    NodeKind.ACTIVITY: _repr_activity,
    NodeKind.FILE: _repr_file,
    NodeKind.FOLDER: _repr_folder,
    NodeKind.EXTERNAL_MODULE: _repr_external_module,
    NodeKind.RAYSERVE_DEPLOYMENT: _repr_rayserve_deployment,
    NodeKind.COMMUNITY: _repr_community,
    NodeKind.PROCESS: _repr_process,
    NodeKind.COMPONENT: _repr_ts_function,
    NodeKind.HOOK: _repr_ts_function,
    NodeKind.INTERFACE: _repr_type_definition,
    NodeKind.TYPE_ALIAS: _repr_type_definition,
    NodeKind.ENUM: _repr_type_definition,
    NodeKind.API_CALL: _repr_api_call,
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def generate_text_representations(graph: KnowledgeGraph) -> dict[str, str]:
    """Generate searchable text representations for all nodes in the graph.

    Returns a mapping of node_id -> text string suitable for BM25 indexing.
    Each node kind has a tailored template that puts the most searchable
    fields (name, file_path) first; a kind without one gets name + path + docstring, so no node is unfindable. What is not
    `is_listed` has none.
    """
    result: dict[str, str] = {}

    for node in graph.iter_nodes():
        text = _REPR_DISPATCH.get(node.kind, _repr_generic)(node) if is_listed(node) else ""
        if text:
            result[node.id] = text

    logger.info("Generated %d text representations", len(result))
    return result


# ---------------------------------------------------------------------------
# Body records: graph header + metadata text + source body (a SEPARATE index)
# ---------------------------------------------------------------------------

#: Kinds whose source body is added to their body record.
BODY_KINDS = frozenset({
    NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS, NodeKind.COMPONENT, NodeKind.HOOK,
    NodeKind.INTERFACE, NodeKind.TYPE_ALIAS, NodeKind.ENUM,
})

#: Body text is cut at this many characters (bodies past it are rare; see the eval's body census).
BODY_MAX_CHARS = 4000

_HEADER_MIN_CONFIDENCE = 0.8
_HEADER_NEIGHBOURS = 3


def load_source_roots(index_dir: str | Path, repo_root: str | Path | None = None) -> dict[str, Path]:
    """Source roots recorded at build time, keeping only those that still exist; ``repo_root`` fills a missing ``""``.

    The literal retriever reads source from these roots, so an index whose repo has moved still works when the
    server is told where the repo is now.
    """
    roots: dict[str, Path] = {}
    path = Path(index_dir) / MANIFEST_FILE
    if path.exists():
        try:
            recorded = json.loads(path.read_text()).get("source_roots", {})
            roots = {prefix: Path(root) for prefix, root in recorded.items() if Path(root).is_dir()}
        except (OSError, ValueError):
            logger.warning("Unreadable search manifest at %s", path, exc_info=True)
    if "" not in roots and repo_root is not None and Path(repo_root).is_dir():
        roots[""] = Path(repo_root)
    return roots


def resolve_source_path(file_path: str, source_roots: dict[str, Path]) -> Path | None:
    """Map a graph ``file_path`` to a file on disk using the longest matching prefix in ``source_roots``; None for one
    that a link, made after the graph was built, takes out of its repository or to a file git ignores."""
    return resolve_source_paths([file_path], source_roots).get(file_path)


def resolve_source_paths(file_paths: Iterable[str], source_roots: dict[str, Path]) -> dict[str, Path]:
    """:func:`resolve_source_path` of many files, without those it has no path for: git is asked once, not per file."""
    under: dict[str, list[str]] = {}
    prefixes = sorted(source_roots, key=len, reverse=True)
    for file_path in file_paths:
        prefix = next((p for p in prefixes if file_path.startswith(p)), None)
        if prefix is not None:
            under.setdefault(prefix, []).append(file_path[len(prefix) :])
    out: dict[str, Path] = {}
    for prefix, names in under.items():
        root, left = source_roots[prefix], set(leads_out(source_roots[prefix], names))
        out.update({prefix + name: root / name for name in names if name not in left})
    return out


def generate_body_representations(
    graph: KnowledgeGraph, source_roots: dict[str, Path], *,
    metadata: dict[str, str] | None = None, only: set[str] | None = None,
) -> dict[str, str]:
    """Searchable records that add context and source to each symbol, for a second BM25 index.

    A record is a header built from the graph (file, enclosing class, signature, top callers and callees,
    community), then the symbol's metadata representation, then its source lines (``BODY_MAX_CHARS`` at most).
    Nodes without a body keep their metadata representation.

    These are kept apart from the metadata records on purpose: folding bodies into the record that carries a
    symbol's name makes every caller that mentions the name look like a match for it, and exact-name ranking gets
    worse. Fusing the two indexes keeps both signals.
    """
    from code_intel.constants import EdgeType

    meta = generate_text_representations(graph) if metadata is None else metadata
    callers: dict[str, list[tuple[float, str]]] = {}
    callees: dict[str, list[tuple[float, str]]] = {}
    community: dict[str, str] = {}
    for edge in graph.iter_edges():
        if only is not None and edge.source_id not in only and edge.target_id not in only:
            continue
        if edge.type == EdgeType.CALLS and edge.confidence >= _HEADER_MIN_CONFIDENCE:
            callees.setdefault(edge.source_id, []).append((edge.confidence, edge.target_id))
            callers.setdefault(edge.target_id, []).append((edge.confidence, edge.source_id))
        elif edge.type == EdgeType.MEMBER_OF:
            community[edge.source_id] = edge.target_id

    def name_of(node_id: str) -> str:
        node = graph.get_node(node_id)
        return node.name if node else node_id.rsplit(":", 2)[-2] if node_id.count(":") >= 2 else node_id

    # A class's own record skips the lines of its methods: they have records of their own, and repeating them would
    # make the class compete with its methods for every string and name inside them.
    method_spans: dict[str, list[tuple[int, int]]] = {}
    for n in graph.iter_nodes():
        if n.kind == NodeKind.METHOD and n.start_line is not None and n.end_line is not None and n.id.count(":") >= 2:
            key = n.id.rsplit(":", 2)[1]
            if "." in key:
                owner = f"{n.file_path}:{key.rsplit('.', 1)[0]}:{NodeKind.CLASS.value}"
                method_spans.setdefault(owner, []).append((n.start_line, n.end_line))

    lines_cache: dict[str, list[str]] = {}
    paths = resolve_source_paths({n.file_path for n in graph.iter_nodes() if n.kind in BODY_KINDS and (only is None or n.id in only)}, source_roots)

    def body_of(node: Node) -> str:
        if node.start_line is None or node.end_line is None:
            return ""
        if node.file_path not in lines_cache:
            path = paths.get(node.file_path)
            try:
                lines_cache[node.file_path] = read_source_text(path, errors="replace").splitlines() if path else []
            except OSError:
                lines_cache[node.file_path] = []
        lines = lines_cache[node.file_path]
        skip = method_spans.get(node.id, []) if node.kind == NodeKind.CLASS else []
        if not skip and node.start_line > 0:
            return "\n".join(lines[node.start_line - 1:node.end_line])[:BODY_MAX_CHARS]
        kept = [
            lines[i - 1]
            for i in range(node.start_line, min(node.end_line, len(lines)) + 1)
            if not any(lo <= i <= hi for lo, hi in skip)
        ]
        return "\n".join(kept)[:BODY_MAX_CHARS]

    result: dict[str, str] = {}
    for node_id, text in meta.items():
        if only is not None and node_id not in only:
            continue
        node = graph.get_node(node_id)
        if node is None or node.kind not in BODY_KINDS:
            result[node_id] = text
            continue
        header = [f"file {node.file_path}"]
        key = node_id.rsplit(":", 2)[1] if node_id.count(":") >= 2 else node.name
        if node.kind == NodeKind.METHOD and "." in key:
            header.append("class " + key.rsplit(".", 1)[0])
        if node.parameters:
            header.append(f"def {node.name}{node.parameters}")
        top_callers = [name_of(i) for _, i in sorted(callers.get(node_id, []), reverse=True)[:_HEADER_NEIGHBOURS]]
        top_callees = [name_of(i) for _, i in sorted(callees.get(node_id, []), reverse=True)[:_HEADER_NEIGHBOURS]]
        if top_callers:
            header.append("called by " + ", ".join(top_callers))
        if top_callees:
            header.append("calls " + ", ".join(top_callees))
        if node_id in community:
            header.append("community " + name_of(community[node_id]))
        result[node_id] = "\n".join(part for part in (" | ".join(header), text, body_of(node)) if part)

    logger.info("Generated %d body representations", len(result))
    return result
