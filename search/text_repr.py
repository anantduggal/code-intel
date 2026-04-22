from __future__ import annotations

import logging
from collections.abc import Callable

from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Node

logger = logging.getLogger(__name__)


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
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def generate_text_representations(graph: KnowledgeGraph) -> dict[str, str]:
    """Generate searchable text representations for all nodes in the graph.

    Returns a mapping of node_id -> text string suitable for BM25 indexing.
    Each node kind has a tailored template that puts the most searchable
    fields (name, file_path) first.
    """
    result: dict[str, str] = {}

    for node in graph.iter_nodes():
        repr_fn = _REPR_DISPATCH.get(node.kind)
        if repr_fn is None:
            logger.debug("No text repr for kind %s", node.kind)
            continue
        text = repr_fn(node)
        if text:
            result[node.id] = text

    logger.info("Generated %d text representations", len(result))
    return result
