"""API surface mapping tool for the code-intelligence MCP server.

Provides bidirectional FE-to-BE endpoint mapping: given a path or FE module,
returns all FE API callers matched to their BE endpoint handlers, with orphan
detection for unmatched FE calls and uncalled BE endpoints.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from mcp.server.fastmcp import FastMCP

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import api_surface_hints
from code_intel.mcp.scope import build_scope_clause

logger = logging.getLogger(__name__)

# FE API module path convention
_FE_MODULE_PREFIX = "frontend/packages/app/src/api/modules/"

# Cap on results to prevent excessive output
_MAX_ENDPOINTS = 50


def _build_path_match_clause(
    path: str,
    node_alias: str,
    param_name: str,
) -> tuple[str, dict[str, str]]:
    """Build Cypher WHERE clause for path matching against node.name.

    Node names store ``"METHOD /v1/path"`` format, so we use CONTAINS
    on the path portion to match regardless of HTTP method.

    For wildcard paths like ``"/v1/invoice*"``, the ``*`` is stripped and
    CONTAINS matches the prefix portion.

    Args:
        path: URL path, optionally with trailing ``*`` wildcard.
        node_alias: Cypher node alias (e.g. ``"ep"``).
        param_name: Cypher parameter name for the match value.

    Returns:
        Tuple of (clause_string, params_dict).
    """
    if path.endswith("*"):
        stripped = path.rstrip("*")
        return (f"{node_alias}.name CONTAINS ${param_name}", {param_name: stripped})

    return (f"{node_alias}.name CONTAINS ${param_name}", {param_name: path})


def _resolve_module_path(module: str) -> str:
    """Convert a short module name to its full frontend file path.

    Args:
        module: Short module name (e.g. ``"invoice"``, ``"draft"``).

    Returns:
        Full path like ``"frontend/packages/app/src/api/modules/invoice.ts"``.
    """
    return f"{_FE_MODULE_PREFIX}{module}.ts"


def _parse_metadata(metadata_str: str | None) -> dict[str, Any]:
    """Parse JSON metadata string, returning empty dict on failure."""
    if not metadata_str:
        return {}
    try:
        return json.loads(metadata_str)
    except (json.JSONDecodeError, TypeError):
        return {}


def _format_matched_endpoints(
    endpoints: list[dict[str, Any]],
    caller_map: dict[str, list[dict[str, Any]]],
) -> str:
    """Format matched endpoint-caller pairs as markdown.

    Groups FE callers under each BE endpoint.

    Args:
        endpoints: List of endpoint dicts with id, name, file_path, start_line.
        caller_map: Mapping of endpoint ID to list of caller dicts.

    Returns:
        Markdown string with endpoints and their callers.
    """
    if not endpoints:
        return ""

    parts: list[str] = [f"### Matched endpoints ({len(endpoints)})"]

    for ep in endpoints:
        ep_ref = format_symbol_ref(ep["name"], ep["file_path"], ep.get("start_line"))
        parts.append(f"\n**{ep_ref}**")

        callers = caller_map.get(ep["id"], [])
        if callers:
            for caller in callers:
                caller_ref = format_symbol_ref(
                    caller["name"], caller["file_path"], caller.get("start_line")
                )
                parts.append(f"  - FE: {caller_ref}")
        else:
            parts.append("  - (no FE callers)")

    return "\n".join(parts)


def _format_orphan_section(
    unmatched_fe: list[dict[str, Any]],
    uncalled_be: list[dict[str, Any]],
) -> str:
    """Format orphan detection sections for unmatched FE calls and uncalled BE endpoints.

    Both sections are always present (show "None" if empty).

    Args:
        unmatched_fe: FE API calls with no matching BE endpoint.
        uncalled_be: BE endpoints with no FE callers in the result set.

    Returns:
        Markdown string with both orphan sections.
    """
    parts: list[str] = []

    # Unmatched FE calls
    parts.append("### Unmatched FE calls")
    if unmatched_fe:
        for call in unmatched_fe:
            ref = format_symbol_ref(call["name"], call["file_path"], call.get("start_line"))
            parts.append(f"- {ref}")
    else:
        parts.append("- None")

    parts.append("")

    # Uncalled BE endpoints
    parts.append("### Uncalled BE endpoints")
    if uncalled_be:
        for ep in uncalled_be:
            ref = format_symbol_ref(ep["name"], ep["file_path"], ep.get("start_line"))
            parts.append(f"- {ref}")
    else:
        parts.append("- None")

    return "\n".join(parts)


def register_api_surface_tool(
    mcp: FastMCP,
    adapter: KuzuAdapter,
    staleness_header: str,
) -> None:
    """Register the api_surface tool on the given MCP server.

    Args:
        mcp: The FastMCP server instance.
        adapter: KuzuAdapter for Cypher graph queries.
        staleness_header: Pre-computed staleness warning string.
    """

    @mcp.tool()
    async def api_surface(
        path: str | None = None,
        module: str | None = None,
        scope: str | None = "cross",
        include_hints: bool = True,
    ) -> str:
        """Map FE API callers to BE endpoint handlers with orphan detection.

        Args:
            path: URL path or wildcard (e.g. "/v1/invoices", "/v1/invoice*").
            module: FE API module name (e.g. "invoice", "draft") -- maps to src/api/modules/{module}.ts.
            scope: Repo filter -- "fe", "be", "cross" (default), or null (all repos).
            include_hints: Set false to suppress Next Steps section.

        Output: Matched FE-BE endpoint pairs, unmatched FE calls, uncalled BE endpoints.

        Related: context (explore a handler) | feature_flag (check endpoint feature gates) | query (find endpoints)
        """
        if not path and not module:
            return staleness_header + "Error: Provide at least one of `path` or `module`."

        output_parts: list[str] = []
        if staleness_header:
            output_parts.append(staleness_header)

        matched_endpoints: list[dict[str, Any]] = []
        caller_map: dict[str, list[dict[str, Any]]] = {}
        unmatched_fe: list[dict[str, Any]] = []
        uncalled_be: list[dict[str, Any]] = []

        if path:
            # -- Path-based query --
            output_parts.append(f"## API Surface: {path}")

            # Q1: Find BE Endpoint nodes matching the path
            match_clause, match_params = _build_path_match_clause(path, "ep", "path_match")
            scope_clause, scope_params = build_scope_clause("ep", scope, param_name="scope_ep")

            cypher_endpoints = (
                f"MATCH (ep:CodeNode) WHERE ep.kind = '{NodeKind.ENDPOINT.value}' "
                f"AND {match_clause}{scope_clause} "
                f"RETURN ep.id, ep.name, ep.file_path, ep.start_line LIMIT {_MAX_ENDPOINTS}"
            )
            ep_params: dict[str, Any] = {}
            ep_params.update(match_params)
            ep_params.update(scope_params)

            try:
                ep_rows = adapter.query(cypher_endpoints, ep_params)
            except Exception:
                logger.exception("Failed to query endpoints for path=%s", path)
                return staleness_header + f"Error: Failed to query endpoints for path '{path}'."

            ep_ids: list[str] = []
            for row in ep_rows:
                ep_id, ep_name, ep_fp, ep_line = row
                matched_endpoints.append({
                    "id": ep_id,
                    "name": ep_name,
                    "file_path": ep_fp,
                    "start_line": ep_line,
                })
                ep_ids.append(ep_id)

            # Q2: Find FE APICall nodes that call matched endpoints via CALLS_ENDPOINT
            if ep_ids:
                cypher_callers = (
                    "MATCH (api:CodeNode)-[r:CodeRelation]->(ep:CodeNode) "
                    f"WHERE ep.id IN $ep_ids AND r.type = '{EdgeType.CALLS_ENDPOINT.value}' "
                    "RETURN api.id, api.name, api.file_path, api.start_line, ep.id"
                )
                try:
                    caller_rows = adapter.query(cypher_callers, {"ep_ids": ep_ids})
                    matched_caller_ids: set[str] = set()
                    for row in caller_rows:
                        api_id, api_name, api_fp, api_line, target_ep_id = row
                        caller_map.setdefault(target_ep_id, []).append({
                            "name": api_name,
                            "file_path": api_fp,
                            "start_line": api_line,
                        })
                        matched_caller_ids.add(api_id)
                except Exception:
                    logger.exception("Failed to query FE callers for endpoints")
                    matched_caller_ids = set()

            # Q3: Find unmatched FE APICall nodes (match path but no CALLS_ENDPOINT target)
            api_match_clause, api_match_params = _build_path_match_clause(path, "api", "api_path_match")
            cypher_all_api = (
                f"MATCH (api:CodeNode) WHERE api.kind = '{NodeKind.API_CALL.value}' "
                f"AND {api_match_clause} "
                "RETURN api.id, api.name, api.file_path, api.start_line"
            )
            try:
                all_api_rows = adapter.query(cypher_all_api, api_match_params)
                matched_caller_ids_set = matched_caller_ids if ep_ids else set()
                for row in all_api_rows:
                    api_id, api_name, api_fp, api_line = row
                    if api_id not in matched_caller_ids_set:
                        unmatched_fe.append({
                            "name": api_name,
                            "file_path": api_fp,
                            "start_line": api_line,
                        })
            except Exception:
                logger.exception("Failed to query unmatched FE API calls")

            # Compute uncalled BE endpoints (matched endpoints with zero callers)
            for ep in matched_endpoints:
                if ep["id"] not in caller_map:
                    uncalled_be.append(ep)

        elif module:
            # -- Module-based query --
            module_path = _resolve_module_path(module)
            output_parts.append(f"## API Surface: {module} ({module_path})")

            # Q1: Find all FE APICall nodes in the module file
            cypher_module_calls = (
                f"MATCH (api:CodeNode) WHERE api.kind = '{NodeKind.API_CALL.value}' "
                "AND api.file_path = $module_path "
                "RETURN api.id, api.name, api.file_path, api.start_line"
            )
            try:
                module_api_rows = adapter.query(cypher_module_calls, {"module_path": module_path})
            except Exception:
                logger.exception("Failed to query API calls in module=%s", module)
                return staleness_header + f"Error: Failed to query API calls in module '{module}'."

            module_api_ids: list[str] = [row[0] for row in module_api_rows]
            module_api_map: dict[str, dict[str, Any]] = {}
            for row in module_api_rows:
                api_id, api_name, api_fp, api_line = row
                module_api_map[api_id] = {
                    "name": api_name,
                    "file_path": api_fp,
                    "start_line": api_line,
                }

            # Q2: Find CALLS_ENDPOINT targets for module API calls
            matched_api_ids: set[str] = set()
            if module_api_ids:
                scope_clause_m, scope_params_m = build_scope_clause("ep", scope, param_name="scope_m")
                cypher_targets = (
                    "MATCH (api:CodeNode)-[r:CodeRelation]->(ep:CodeNode) "
                    f"WHERE api.id IN $api_ids AND r.type = '{EdgeType.CALLS_ENDPOINT.value}'"
                    f"{scope_clause_m} "
                    "RETURN api.id, ep.id, ep.name, ep.file_path, ep.start_line"
                )
                target_params: dict[str, Any] = {"api_ids": module_api_ids}
                target_params.update(scope_params_m)

                try:
                    target_rows = adapter.query(cypher_targets, target_params)
                    ep_seen: set[str] = set()
                    for row in target_rows:
                        api_id, ep_id, ep_name, ep_fp, ep_line = row
                        matched_api_ids.add(api_id)

                        if ep_id not in ep_seen:
                            matched_endpoints.append({
                                "id": ep_id,
                                "name": ep_name,
                                "file_path": ep_fp,
                                "start_line": ep_line,
                            })
                            ep_seen.add(ep_id)

                        api_info = module_api_map.get(api_id, {})
                        caller_map.setdefault(ep_id, []).append({
                            "name": api_info.get("name", ""),
                            "file_path": api_info.get("file_path", ""),
                            "start_line": api_info.get("start_line"),
                        })
                except Exception:
                    logger.exception("Failed to query CALLS_ENDPOINT targets for module=%s", module)

            # Unmatched FE calls = module API calls not in matched set
            for api_id, api_info in module_api_map.items():
                if api_id not in matched_api_ids:
                    unmatched_fe.append(api_info)

        # -- Format output --
        matched_section = _format_matched_endpoints(matched_endpoints, caller_map)
        if matched_section:
            output_parts.append("")
            output_parts.append(matched_section)

        output_parts.append("")
        output_parts.append(_format_orphan_section(unmatched_fe, uncalled_be))

        # Hints
        if include_hints:
            output_parts.append(
                api_surface_hints(
                    match_count=len(matched_endpoints),
                    unmatched_fe_count=len(unmatched_fe),
                    uncalled_be_count=len(uncalled_be),
                )
            )

        return "\n".join(output_parts)
