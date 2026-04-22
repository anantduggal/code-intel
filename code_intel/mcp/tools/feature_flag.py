"""Feature-flag tracing tool for the code-intelligence MCP server.

Traces a feature flag across FE and BE: gated components, behaviors,
variants, dead signals. Provides a complete cross-repo picture in one call.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from mcp.server.fastmcp import FastMCP

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import feature_flag_hints
from code_intel.mcp.scope import build_scope_clause

logger = logging.getLogger(__name__)

# Schema type display names
_SCHEMA_TYPE_LABELS: dict[str, str] = {
    "toggle": "TOGGLE",
    "variant": "DEFAULT_VARIANTS",
    "enum": "ENUM",
    "unknown": "UNKNOWN",
}

# Cap on wildcard results to prevent excessive output
_MAX_FLAGS = 20


def _build_key_match_clause(
    key: str,
    node_alias: str,
    param_name: str,
) -> tuple[str, dict[str, str]]:
    """Build Cypher WHERE clause for wildcard key matching.

    Translates ``*`` wildcards into Cypher string predicates:
    - ``"checkout-v2"`` (no ``*``) -> exact: ``node.name = $param``
    - ``"invoice*"`` (trailing ``*``) -> prefix: ``starts_with(node.name, $param)``
    - ``"*paywall*"`` (both ends) -> contains: ``node.name CONTAINS $param``
    - ``"*paywall"`` (leading ``*``) -> suffix: ``node.name ENDS WITH $param``

    No regex -- prevents Cypher injection.
    """
    if "*" not in key:
        return (f"{node_alias}.name = ${param_name}", {param_name: key})

    stripped = key.strip("*")
    if key.startswith("*") and key.endswith("*"):
        return (f"{node_alias}.name CONTAINS ${param_name}", {param_name: stripped})
    if key.endswith("*"):
        return (f"starts_with({node_alias}.name, ${param_name})", {param_name: stripped})
    if key.startswith("*"):
        return (f"{node_alias}.name ENDS WITH ${param_name}", {param_name: stripped})

    # Fallback: treat as exact
    return (f"{node_alias}.name = ${param_name}", {param_name: key})


def _parse_metadata(metadata_str: str | None) -> dict[str, Any]:
    """Parse JSON metadata string, returning empty dict on failure."""
    if not metadata_str:
        return {}
    try:
        return json.loads(metadata_str)
    except (json.JSONDecodeError, TypeError):
        return {}


def _format_flag_header(flag_key: str, metadata: dict[str, Any]) -> str:
    """Format the header section for a single feature flag.

    Returns markdown with flag key, type, possible values, and status.
    """
    schema_type = metadata.get("schema_type", "unknown")
    type_label = _SCHEMA_TYPE_LABELS.get(schema_type, schema_type.upper())
    possible_values = metadata.get("possible_values")

    parts: list[str] = [f"## Feature Flag: {flag_key}"]

    # Type line
    type_line = f"**Type:** {type_label}"
    if possible_values and isinstance(possible_values, list):
        type_line += f" ({' | '.join(str(v) for v in possible_values)})"
    parts.append(type_line)

    # Status line
    fe_missing = metadata.get("fe_missing", False)
    be_missing = metadata.get("be_missing", False)
    if fe_missing:
        status = "BE only (not in FE)"
    elif be_missing:
        status = "FE only (not in BE)"
    else:
        status = "Active on both FE and BE"
    parts.append(f"**Status:** {status}")

    return "\n".join(parts)


def _format_fe_section(
    fe_gates: list[dict[str, Any]],
    renders_map: dict[str, list[dict[str, Any]]],
) -> str:
    """Format the Frontend section showing gated components and their RENDERS children.

    Args:
        fe_gates: List of FE gated symbol dicts with id, name, kind, file_path, start_line, gate_type.
        renders_map: Mapping of gated symbol ID to list of child dicts with name, kind.
    """
    if not fe_gates:
        return ""

    parts: list[str] = [f"### Frontend ({len(fe_gates)} gated component{'s' if len(fe_gates) != 1 else ''})"]

    for gate in fe_gates:
        ref = format_symbol_ref(gate["name"], gate["file_path"], gate.get("start_line"))
        gate_type = gate.get("gate_type", "unknown")
        variant = gate.get("variant")

        gate_desc = f"gate: {gate_type}"
        if gate_type == "variant" and variant:
            gate_desc = f"gate: variant='{variant}'"

        line = f"- {ref} ({gate_desc})"

        # Append renders children if present
        children = renders_map.get(gate["id"], [])
        if children:
            child_names = ", ".join(c["name"] for c in children)
            line += f" -> renders {child_names}"

        parts.append(line)

    return "\n".join(parts)


def _format_be_section(be_gates: list[dict[str, Any]]) -> str:
    """Format the Backend section showing gated functions.

    Args:
        be_gates: List of BE gated symbol dicts with id, name, kind, file_path, start_line, gate_type.
    """
    if not be_gates:
        return ""

    parts: list[str] = [f"### Backend ({len(be_gates)} gated function{'s' if len(be_gates) != 1 else ''})"]

    for gate in be_gates:
        ref = format_symbol_ref(gate["name"], gate["file_path"], gate.get("start_line"))
        gate_type = gate.get("gate_type", "unknown")
        parts.append(f"- {ref} (gate: {gate_type})")

    return "\n".join(parts)


def _format_dead_signals(metadata: dict[str, Any]) -> str:
    """Format the dead flag signals section.

    Always included -- answers 'is this flag wired up correctly?' proactively.
    """
    fe_missing = metadata.get("fe_missing", False)
    be_missing = metadata.get("be_missing", False)

    parts: list[str] = ["### Dead flag signals"]

    if fe_missing:
        parts.append("- Flag exists in BE but not in FE (not in FE)")
    elif be_missing:
        parts.append("- Flag exists in FE but not in BE (not in BE)")
    else:
        parts.append("- None (exists on both FE and BE)")

    return "\n".join(parts)


def register_feature_flag_tool(
    mcp: FastMCP,
    adapter: KuzuAdapter,
    staleness_header: str,
) -> None:
    """Register the feature_flag tool on the given MCP server.

    Args:
        mcp: The FastMCP server instance.
        adapter: KuzuAdapter for Cypher graph queries.
        staleness_header: Pre-computed staleness warning string.
    """

    @mcp.tool()
    async def feature_flag(
        key: str,
        scope: str | None = "cross",
        include_hints: bool = True,
    ) -> str:
        """Trace a feature flag across FE and BE: gated components, behaviors, variants, dead signals.

        Args:
            key: Flag key or wildcard pattern (e.g. "checkout-v2", "invoice*", "*paywall*").
            scope: Repo filter -- "fe", "be", "cross" (default), or null (all repos).
            include_hints: Set false to suppress Next Steps section.

        Output: Flag header, FE gated components with RENDERS children, BE gated functions, dead flag signals.

        Related: context (explore a gated symbol) | api_surface (FE-BE endpoint mapping) | query (find flag keys)
        """
        # Q1: Find FeatureFlag nodes by key
        match_clause, match_params = _build_key_match_clause(key, "flag", "key_match")
        cypher_find = (
            f"MATCH (flag:CodeNode) WHERE flag.kind = '{NodeKind.FEATURE_FLAG.value}' "
            f"AND {match_clause} "
            "RETURN flag.id, flag.name, flag.metadata"
        )
        try:
            flag_rows = adapter.query(cypher_find, match_params)
        except Exception:
            logger.exception("Failed to query feature flags for key=%s", key)
            return staleness_header + f"Error: Failed to query feature flags for key '{key}'."

        if not flag_rows:
            return staleness_header + f"No feature flags found matching '{key}'."

        # Cap at max flags
        if len(flag_rows) > _MAX_FLAGS:
            flag_rows = flag_rows[:_MAX_FLAGS]

        output_parts: list[str] = []
        if staleness_header:
            output_parts.append(staleness_header)

        total_fe_gates = 0
        total_be_gates = 0
        has_dead_signal = False

        for flag_id, flag_name, flag_meta_str in flag_rows:
            flag_meta = _parse_metadata(flag_meta_str)

            # Check dead signals
            if flag_meta.get("fe_missing") or flag_meta.get("be_missing"):
                has_dead_signal = True

            # Header
            output_parts.append(_format_flag_header(flag_name, flag_meta))

            # Q2: GATES edges from flag to gated symbols
            # No scope filter on gated targets — a flag's GATES always span repos.
            # The scope param filters which *flags* to find (Q1), not their targets.
            cypher_gates = (
                "MATCH (flag:CodeNode)-[g:CodeRelation]->(gated:CodeNode) "
                f"WHERE flag.id = $fid AND g.type = '{EdgeType.GATES.value}' "
                "RETURN gated.id, gated.name, gated.kind, gated.file_path, "
                "gated.start_line, gated.repo, g.metadata"
            )
            gates_params: dict[str, Any] = {"fid": flag_id}

            try:
                gates_rows = adapter.query(cypher_gates, gates_params)
            except Exception:
                logger.exception("Failed to query GATES edges for flag=%s", flag_id)
                gates_rows = []

            # Partition gates into FE and BE
            fe_gates: list[dict[str, Any]] = []
            be_gates: list[dict[str, Any]] = []
            fe_gated_ids: list[str] = []

            for row in gates_rows:
                gated_id, gated_name, gated_kind, gated_fp, gated_line, gated_repo, gate_meta_str = row
                gate_meta = _parse_metadata(gate_meta_str)

                gate_info: dict[str, Any] = {
                    "id": gated_id,
                    "name": gated_name,
                    "kind": gated_kind,
                    "file_path": gated_fp,
                    "start_line": gated_line,
                    "repo": gated_repo,
                    "gate_type": gate_meta.get("gate_type", "unknown"),
                    "variant": gate_meta.get("variant"),
                }

                if gated_repo == "fe" and gated_kind in (NodeKind.COMPONENT.value, NodeKind.HOOK.value):
                    fe_gates.append(gate_info)
                    fe_gated_ids.append(gated_id)
                elif gated_repo == "fe":
                    fe_gates.append(gate_info)
                else:
                    be_gates.append(gate_info)

            total_fe_gates += len(fe_gates)
            total_be_gates += len(be_gates)

            # Q3: 1-hop RENDERS from FE gated components
            renders_map: dict[str, list[dict[str, Any]]] = {}
            if fe_gated_ids:
                cypher_renders = (
                    "MATCH (parent:CodeNode)-[r:CodeRelation]->(child:CodeNode) "
                    f"WHERE parent.id IN $gated_ids AND r.type = '{EdgeType.RENDERS.value}' "
                    "RETURN parent.id, child.name, child.kind"
                )
                try:
                    renders_rows = adapter.query(cypher_renders, {"gated_ids": fe_gated_ids})
                    for parent_id, child_name, child_kind in renders_rows:
                        renders_map.setdefault(parent_id, []).append(
                            {"name": child_name, "kind": child_kind}
                        )
                except Exception:
                    logger.exception("Failed to query RENDERS edges for gated components")

            # Format sections
            fe_section = _format_fe_section(fe_gates, renders_map)
            if fe_section:
                output_parts.append("")
                output_parts.append(fe_section)

            be_section = _format_be_section(be_gates)
            if be_section:
                output_parts.append("")
                output_parts.append(be_section)

            # Dead signals
            output_parts.append("")
            output_parts.append(_format_dead_signals(flag_meta))

        # Hints
        if include_hints:
            output_parts.append(
                feature_flag_hints(
                    flag_count=len(flag_rows),
                    fe_gate_count=total_fe_gates,
                    be_gate_count=total_be_gates,
                    has_dead_signal=has_dead_signal,
                )
            )

        return "\n".join(output_parts)
