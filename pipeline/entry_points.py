"""Detect entry points (Endpoints, Workflows, Activities) from decorator patterns.

Pipeline stage: takes a KnowledgeGraph enriched with Function/Class/Method nodes
(from Phase 3 parser), scans for decorator patterns via tree-sitter AST, creates
Endpoint/Workflow/Activity nodes and ROUTES_TO edges to their handler definitions.

Routes (Endpoint nodes) come from the framework plug-ins in ``pipeline/frameworks``
(FastAPI, Flask, Django, ...); this module keeps the Temporal and Ray Serve nodes.

Runs after parse_repo (needs decorator data). Does NOT modify the parser.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any

import tree_sitter_python
from tree_sitter import Language, Parser

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from pipeline.parse_cache import cached_parse
from pipeline.source import read_source

if TYPE_CHECKING:
    from pipeline.frameworks.context import PreviousNotes

logger = logging.getLogger(__name__)

PY_LANGUAGE = Language(tree_sitter_python.language())

# Sentinel returned by _extract_keyword_arg when value is dynamic (e.g. function call)
_DYNAMIC_VALUE = "__DYNAMIC__"

# The nodes this stage makes, each with a ROUTES_TO edge to its handler: framework endpoints, workflows, activities and
# deployments. Each is a node of the file it is declared in, so a refresh re-detects a file holding one when it drops
# that file's outgoing edges.
ROUTE_NODE_KINDS = frozenset({NodeKind.ENDPOINT, NodeKind.WORKFLOW, NodeKind.ACTIVITY, NodeKind.RAYSERVE_DEPLOYMENT})


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def detect_entry_points(
    graph: KnowledgeGraph,
    repo_path: Path,
    changed_files: set[str] | None = None,
    frontend_root: Path | None = None,
    *,
    previous: PreviousNotes | None = None,
) -> KnowledgeGraph:
    """Detect entry points and add Endpoint/Workflow/Activity nodes + ROUTES_TO edges.

    Routes come from the framework plug-ins (``pipeline/frameworks``: FastAPI, Flask, Django, ...).
    Then scans all Function/Class/Method nodes for decorator patterns:
    - Temporal @workflow.defn(name=...) -> Workflow node
    - Temporal @activity.defn(name=...) -> Activity node

    For each match, creates the entry point node and a ROUTES_TO edge
    to the decorated handler function/class/method.

    Args:
        graph: KnowledgeGraph with nodes from Phases 2-5.
        repo_path: Absolute path to the repository root.
        changed_files: If provided, only these files' decorators are scanned for workflows and activities;
            other files' are preserved from the previous build. Framework routes are found again in every file
            (a route's path can come from another file's mount).
        frontend_root: The ``--frontend`` repository, whose files the graph holds under ``frontend/``; the
            TypeScript/JavaScript framework plug-ins read them from there.
        previous: Previous framework notes for comparing edited files with their replacements.

    Returns:
        The same KnowledgeGraph enriched with entry point nodes and ROUTES_TO edges.
    """
    # Routes: every framework plug-in (pipeline/frameworks)
    from pipeline.frameworks.stage import detect_framework_endpoints

    roots = [("", repo_path)] + ([("frontend/", frontend_root)] if frontend_root is not None else [])
    detect_framework_endpoints(graph, roots, previous=previous)

    if changed_files is not None:  # what the last build found in these files is found again
        graph.remove_edges([edge for edge in graph.get_edges(EdgeType.ROUTES_TO) if _is_found_in(graph, edge, changed_files)])

    # Step 1: Pre-filter candidate files by scanning existing node decorators
    candidates = _collect_candidates(graph, changed_files=changed_files)

    if not candidates:
        logger.info("Entry point detection: no workflow/activity/deployment candidates found")
        return graph

    # Step 2: For each candidate file, re-parse with tree-sitter and extract entry points
    parser = Parser(PY_LANGUAGE)
    stats = _Stats()

    for file_path in candidates:
        try:
            source = read_source(repo_path / file_path)
        except OSError:
            logger.warning("Could not read file for entry point detection: %s", file_path)
            continue

        tree = cached_parse(parser, source)
        if tree.root_node.has_error:
            logger.warning("Parse error in file, skipping entry point detection: %s", file_path)
            continue

        _process_file(tree.root_node, file_path, graph, stats)

    logger.info(
        "Entry point detection complete: %d workflows, %d activities, %d deployments (%d skipped)",
        stats.workflows,
        stats.activities,
        stats.deployments,
        stats.skipped,
    )

    return graph


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------


def _is_found_in(graph: KnowledgeGraph, route: Edge, files: set[str]) -> bool:
    """Whether a decorator in one of *files* says this route; those of the framework plug-ins are no matter of this scan."""
    made, handler = graph.get_node(route.source_id), graph.get_node(route.target_id)
    return made is not None and made.kind != NodeKind.ENDPOINT and handler is not None and handler.file_path in files


class _Stats:
    __slots__ = ("activities", "deployments", "endpoints", "skipped", "workflows")

    def __init__(self) -> None:
        self.endpoints = 0
        self.workflows = 0
        self.activities = 0
        self.deployments = 0
        self.skipped = 0


# ---------------------------------------------------------------------------
# Candidate collection
# ---------------------------------------------------------------------------


def _collect_candidates(
    graph: KnowledgeGraph,
    changed_files: set[str] | None = None,
) -> dict[str, set[str]]:
    """Scan graph nodes for decorator patterns and group by file_path.

    Args:
        graph: KnowledgeGraph with Function/Class/Method nodes.
        changed_files: If provided, only consider nodes in these files.

    Returns a dict of file_path -> set of node names that have matching decorators.
    """
    candidates: dict[str, set[str]] = {}

    for node in list(graph.iter_nodes()):  # snapshot: loop adds Endpoint/Workflow/Activity nodes
        if node.kind not in (NodeKind.FUNCTION, NodeKind.CLASS, NodeKind.METHOD):
            continue
        if not node.decorators:
            continue
        if changed_files is not None and node.file_path not in changed_files:
            continue

        has_match = False
        for dec in node.decorators:
            # Temporal workflow
            if "workflow.defn" in dec:
                has_match = True
            # Temporal activity
            if "activity.defn" in dec:
                has_match = True
            # Ray Serve deployment
            if "serve.deployment" in dec:
                has_match = True
            if has_match:
                break

        if has_match:
            candidates.setdefault(node.file_path, set()).add(node.name)

    return candidates


# ---------------------------------------------------------------------------
# File processing
# ---------------------------------------------------------------------------


def _process_file(
    root_node: Any,
    file_path: str,
    graph: KnowledgeGraph,
    stats: _Stats,
) -> None:
    """Process a single file's AST to extract entry point nodes and edges."""
    _walk_definitions(root_node.children, file_path, graph, stats, parent_class=None)


def _walk_definitions(
    children: list[Any],
    file_path: str,
    graph: KnowledgeGraph,
    stats: _Stats,
    parent_class: str | None,
) -> None:
    """Walk AST children looking for decorated definitions."""
    for child in children:
        actual = child
        decorator_nodes: list[Any] = []

        if child.type == "decorated_definition":
            for dec_child in child.children:
                if dec_child.type == "decorator":
                    decorator_nodes.append(dec_child)
            definition = child.child_by_field_name("definition")
            if definition is None:
                continue
            actual = definition

        if actual.type == "function_definition":
            name_node = actual.child_by_field_name("name")
            if name_node is None:
                continue
            func_name = name_node.text.decode("utf-8", errors="replace")

            for dec_node in decorator_nodes:
                # Activity on standalone function (routes come from pipeline/frameworks)
                if _is_activity_defn_decorator(dec_node):
                    _handle_activity(dec_node, decorator_nodes, file_path, func_name, parent_class, graph, stats)

        elif actual.type == "class_definition":
            name_node = actual.child_by_field_name("name")
            if name_node is None:
                continue
            cls_name = name_node.text.decode("utf-8", errors="replace")

            for dec_node in decorator_nodes:
                # Workflow
                if _is_workflow_defn_decorator(dec_node):
                    _handle_workflow(dec_node, decorator_nodes, file_path, cls_name, graph, stats)
                # Ray Serve deployment
                elif _is_serve_deployment_decorator(dec_node):
                    _handle_rayserve_deployment(dec_node, decorator_nodes, file_path, cls_name, graph, stats)

            # Recurse into class body for methods (activities can be class methods)
            body = actual.child_by_field_name("body")
            if body:
                _walk_definitions(body.children, file_path, graph, stats, parent_class=cls_name)


# ---------------------------------------------------------------------------
# Decorator matchers
# ---------------------------------------------------------------------------




def _is_workflow_defn_decorator(decorator_node: Any) -> bool:
    """Check if a decorator is @workflow.defn(...)."""
    for child in decorator_node.children:
        if child.type == "call":
            func = child.child_by_field_name("function")
            if func and func.type == "attribute":
                obj = func.child_by_field_name("object")
                attr = func.child_by_field_name("attribute")
                if (
                    obj
                    and obj.text.decode("utf-8", errors="replace") == "workflow"
                    and attr
                    and attr.text.decode("utf-8", errors="replace") == "defn"
                ):
                    return True
        # Also match bare @workflow.defn (without parentheses)
        if child.type == "attribute":
            obj = child.child_by_field_name("object")
            attr = child.child_by_field_name("attribute")
            if obj and obj.text.decode("utf-8", errors="replace") == "workflow" and attr and attr.text.decode("utf-8", errors="replace") == "defn":
                return True
    return False


def _is_activity_defn_decorator(decorator_node: Any) -> bool:
    """Check if a decorator is @activity.defn(...)."""
    for child in decorator_node.children:
        if child.type == "call":
            func = child.child_by_field_name("function")
            if func and func.type == "attribute":
                obj = func.child_by_field_name("object")
                attr = func.child_by_field_name("attribute")
                if (
                    obj
                    and obj.text.decode("utf-8", errors="replace") == "activity"
                    and attr
                    and attr.text.decode("utf-8", errors="replace") == "defn"
                ):
                    return True
        # Also match bare @activity.defn (without parentheses)
        if child.type == "attribute":
            obj = child.child_by_field_name("object")
            attr = child.child_by_field_name("attribute")
            if obj and obj.text.decode("utf-8", errors="replace") == "activity" and attr and attr.text.decode("utf-8", errors="replace") == "defn":
                return True
    return False


def _has_heartbeater_decorator(decorator_nodes: list[Any]) -> bool:
    """Check if any decorator in the list is @heartbeat_task or @async_heartbeat_task."""
    for dec_node in decorator_nodes:
        text = dec_node.text.decode("utf-8", errors="replace")
        if "heartbeat_task" in text:
            return True
    return False


def _is_job_config_decorator(decorator_node: Any) -> bool:
    """Check if a decorator is @job_config(...)."""
    for child in decorator_node.children:
        if child.type == "call":
            func = child.child_by_field_name("function")
            if func and func.type == "identifier" and func.text.decode("utf-8", errors="replace") == "job_config":
                return True
    return False


def _is_serve_deployment_decorator(decorator_node: Any) -> bool:
    """Check if a decorator is @serve.deployment(...)."""
    for child in decorator_node.children:
        if child.type == "call":
            func = child.child_by_field_name("function")
            if func and func.type == "attribute":
                obj = func.child_by_field_name("object")
                attr = func.child_by_field_name("attribute")
                if (
                    obj
                    and obj.text.decode("utf-8", errors="replace") == "serve"
                    and attr
                    and attr.text.decode("utf-8", errors="replace") == "deployment"
                ):
                    return True
        # Bare @serve.deployment without parentheses (unlikely but safe)
        if child.type == "attribute":
            obj = child.child_by_field_name("object")
            attr = child.child_by_field_name("attribute")
            if obj and obj.text.decode("utf-8", errors="replace") == "serve" and attr and attr.text.decode("utf-8", errors="replace") == "deployment":
                return True
    return False


def _is_serve_ingress_decorator(decorator_node: Any) -> bool:
    """Check if a decorator is @serve.ingress(...)."""
    for child in decorator_node.children:
        if child.type == "call":
            func = child.child_by_field_name("function")
            if func and func.type == "attribute":
                obj = func.child_by_field_name("object")
                attr = func.child_by_field_name("attribute")
                if (
                    obj
                    and obj.text.decode("utf-8", errors="replace") == "serve"
                    and attr
                    and attr.text.decode("utf-8", errors="replace") == "ingress"
                ):
                    return True
    return False


# ---------------------------------------------------------------------------
# Argument extraction helpers
# ---------------------------------------------------------------------------




def _extract_keyword_arg(decorator_node: Any, keyword: str) -> str | None:
    """Extract a keyword argument value from a decorator call.

    Returns the text of the value node, or None if not found.
    Handles: string literals, identifiers, dotted attributes.
    """
    for child in decorator_node.children:
        if child.type == "call":
            args = child.child_by_field_name("arguments")
            if args is None:
                continue
            for arg in args.named_children:
                if arg.type == "keyword_argument":
                    name_node = arg.child_by_field_name("name")
                    value_node = arg.child_by_field_name("value")
                    if name_node and name_node.text.decode("utf-8", errors="replace") == keyword and value_node:
                        # Check for dynamic values (function calls) -- can't resolve statically
                        if value_node.type == "call":
                            logger.warning(
                                "Dynamic decorator argument '%s' (function call), skipping",
                                keyword,
                            )
                            return _DYNAMIC_VALUE
                        return value_node.text.decode("utf-8", errors="replace")
    return None






def _extract_resource_from_ray_actor_options(decorator_node: Any, resource_key: str) -> str | None:
    """Extract num_cpus or num_gpus from ray_actor_options dict in @serve.deployment().

    Walks the tree-sitter AST to find keyword_argument 'ray_actor_options',
    then inspects its dictionary value for the requested key.
    """
    for child in decorator_node.children:
        if child.type != "call":
            continue
        args = child.child_by_field_name("arguments")
        if args is None:
            continue
        for arg in args.named_children:
            if arg.type != "keyword_argument":
                continue
            name_node = arg.child_by_field_name("name")
            if not name_node or name_node.text.decode("utf-8", errors="replace") != "ray_actor_options":
                continue
            value_node = arg.child_by_field_name("value")
            if not value_node or value_node.type != "dictionary":
                continue
            for pair in value_node.named_children:
                if pair.type != "pair":
                    continue
                key_node = pair.child_by_field_name("key")
                val_node = pair.child_by_field_name("value")
                if key_node and val_node:
                    key_text = key_node.text.decode("utf-8", errors="replace").strip("\"'")
                    if key_text == resource_key:
                        return val_node.text.decode("utf-8", errors="replace")
    return None


# ---------------------------------------------------------------------------
# Entry point handlers
# ---------------------------------------------------------------------------


def _register(graph: KnowledgeGraph, node: Node) -> None:
    """Keep the last declaration in git file order, even during a partial replay.

    A full walk visits tracked paths in order. Replaying an earlier file must
    still add its handler edge without overwriting a later file's metadata.
    Within one file the last decorator still wins.
    """
    existing = graph.get_node(node.id)
    if existing is None or existing.file_path <= node.file_path:
        graph.add_node(node)


def _handle_workflow(
    decorator_node: Any,
    all_decorator_nodes: list[Any],
    file_path: str,
    cls_name: str,
    graph: KnowledgeGraph,
    stats: _Stats,
) -> None:
    """Create a Workflow node and ROUTES_TO edge for a Temporal workflow decorator."""
    workflow_name = _extract_keyword_arg(decorator_node, "name")
    if workflow_name == _DYNAMIC_VALUE:
        stats.skipped += 1
        return
    if workflow_name is None:
        # Temporal defaults to class name when name= not provided
        workflow_name = cls_name
    else:
        workflow_name = workflow_name.strip("\"'")

    # Look for companion @job_config(business_domain=...) decorator
    business_domain: str | None = None
    for dec_node in all_decorator_nodes:
        if _is_job_config_decorator(dec_node):
            bd_raw = _extract_keyword_arg(dec_node, "business_domain")
            if bd_raw:
                business_domain = bd_raw.strip("\"'")
            break

    # Create Workflow node
    workflow_id = f"workflow:{workflow_name}"
    workflow_node = Node(
        id=workflow_id,
        name=workflow_name,
        kind=NodeKind.WORKFLOW,
        file_path=file_path,
        start_line=decorator_node.start_point[0] + 1,
        end_line=decorator_node.start_point[0] + 1,
        metadata={
            "workflow_name": workflow_name,
            "business_domain": business_domain,
        },
    )
    _register(graph, workflow_node)

    # ROUTES_TO the Class (not the method) per CONTEXT.md decision
    target_id = _find_target_node_id(graph, file_path, cls_name, None, NodeKind.CLASS)
    if target_id is None:
        logger.warning("Target class node not found for workflow %s in %s", workflow_id, file_path)
        stats.skipped += 1
        return

    graph.add_edge(
        Edge(
            source_id=workflow_id,
            target_id=target_id,
            type=EdgeType.ROUTES_TO,
        )
    )
    stats.workflows += 1


def _handle_activity(
    decorator_node: Any,
    all_decorator_nodes: list[Any],
    file_path: str,
    func_name: str,
    parent_class: str | None,
    graph: KnowledgeGraph,
    stats: _Stats,
) -> None:
    """Create an Activity node and ROUTES_TO edge for a Temporal activity decorator."""
    activity_name = _extract_keyword_arg(decorator_node, "name")
    if activity_name == _DYNAMIC_VALUE:
        stats.skipped += 1
        return
    if activity_name is None:
        # Temporal defaults to function name when name= not provided
        activity_name = func_name
    else:
        activity_name = activity_name.strip("\"'")

    has_heartbeater = _has_heartbeater_decorator(all_decorator_nodes)

    # Create Activity node
    activity_id = f"activity:{activity_name}"
    activity_node = Node(
        id=activity_id,
        name=activity_name,
        kind=NodeKind.ACTIVITY,
        file_path=file_path,
        start_line=decorator_node.start_point[0] + 1,
        end_line=decorator_node.start_point[0] + 1,
        metadata={
            "activity_name": activity_name,
            "has_heartbeater": has_heartbeater,
        },
    )
    _register(graph, activity_node)

    # Target: Method if inside class, Function if standalone
    if parent_class:
        target_kind = NodeKind.METHOD
    else:
        target_kind = NodeKind.FUNCTION

    target_id = _find_target_node_id(graph, file_path, func_name, parent_class, target_kind)
    if target_id is None:
        logger.warning("Target node not found for activity %s in %s", activity_id, file_path)
        stats.skipped += 1
        return

    graph.add_edge(
        Edge(
            source_id=activity_id,
            target_id=target_id,
            type=EdgeType.ROUTES_TO,
        )
    )
    stats.activities += 1


def _handle_rayserve_deployment(
    decorator_node: Any,
    all_decorator_nodes: list[Any],
    file_path: str,
    cls_name: str,
    graph: KnowledgeGraph,
    stats: _Stats,
) -> None:
    """Create a RayServeDeployment node and ROUTES_TO edge for a Ray Serve deployment class."""
    module_name = Path(file_path).stem  # e.g., "language_detection_service"

    # Extract metadata from @serve.deployment() kwargs
    num_cpus = _extract_resource_from_ray_actor_options(decorator_node, "num_cpus")
    num_gpus = _extract_resource_from_ray_actor_options(decorator_node, "num_gpus")
    has_user_config = _extract_keyword_arg(decorator_node, "user_config") is not None

    # Check for @serve.ingress among sibling decorators
    has_ingress = any(_is_serve_ingress_decorator(d) for d in all_decorator_nodes)

    # Create node
    deployment_id = f"rayserve:{module_name}:{cls_name}"
    deployment_node = Node(
        id=deployment_id,
        name=cls_name,
        kind=NodeKind.RAYSERVE_DEPLOYMENT,
        file_path=file_path,
        start_line=decorator_node.start_point[0] + 1,
        end_line=decorator_node.start_point[0] + 1,
        metadata={
            "num_cpus": num_cpus,
            "num_gpus": num_gpus,
            "has_user_config": has_user_config,
            "has_ingress": has_ingress,
        },
    )
    _register(graph, deployment_node)

    # ROUTES_TO the Class node
    target_id = _find_target_node_id(graph, file_path, cls_name, None, NodeKind.CLASS)
    if target_id is None:
        logger.warning("Target class not found for deployment %s in %s", deployment_id, file_path)
        stats.skipped += 1
        return

    graph.add_edge(
        Edge(
            source_id=deployment_id,
            target_id=target_id,
            type=EdgeType.ROUTES_TO,
        )
    )
    stats.deployments += 1


# ---------------------------------------------------------------------------
# Target node resolution
# ---------------------------------------------------------------------------


def _find_target_node_id(
    graph: KnowledgeGraph,
    file_path: str,
    definition_name: str,
    parent_class: str | None,
    kind: NodeKind,
) -> str | None:
    """Find the target Function/Class/Method node ID in the graph.

    Constructs the expected composite ID and verifies it exists.
    """
    if kind == NodeKind.METHOD and parent_class:
        node_id = f"{file_path}:{parent_class}.{definition_name}:{kind}"
    else:
        node_id = f"{file_path}:{definition_name}:{kind}"

    if graph.get_node(node_id) is not None:
        return node_id

    logger.debug("Node not found in graph: %s", node_id)
    return None
