"""Feature-flag tracing tool for the code-intelligence MCP server.

Traces a feature flag across FE and BE: gated components, behaviors,
variants, dead signals. Provides a complete cross-repo picture in one call.
"""

from __future__ import annotations

import json
import logging
from typing import Any, NamedTuple

from mcp.server.fastmcp import FastMCP

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import feature_flag_hints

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

# FE gated symbols whose RENDERS children the reply names
_RENDERING_KINDS = (NodeKind.COMPONENT.value, NodeKind.HOOK.value)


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
    """Parse a JSON metadata string: normally an object; ``{}`` when it is empty or not JSON. JSON that is not an object
    (a list, a number) is returned as it is, and the ``.get`` calls on it then raise."""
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
    """Format the Frontend section: every FE gated symbol (the heading calls them all components), with the RENDERS
    children of those that have any.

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
    """Format the Backend section: every BE gated symbol (the heading calls them all functions).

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
        try:
            flags = _flags_matching(adapter, key)
        except Exception:
            logger.exception("Failed to query feature flags for key=%s", key)
            return staleness_header + f"Error: Failed to query feature flags for key '{key}'."
        if not flags:
            return staleness_header + f"No feature flags found matching '{key}'."
        if len(flags) > _MAX_FLAGS:
            flags = flags[:_MAX_FLAGS]
        # KNOWN GAP: no query applies `scope`, although the docstring above calls it a repo filter. Applying it changes
        # replies, so it is left to its own change.
        sections = [_flag_section(adapter, flag_id, name, meta) for flag_id, name, meta in flags]

        output_parts = [staleness_header] if staleness_header else []
        for section in sections:
            output_parts += section.lines
        if include_hints:
            output_parts.append(_hints(sections))
        return "\n".join(output_parts)


class _FlagSection(NamedTuple):
    """One flag's part of the reply, and what the hints count."""

    lines: list[str]
    fe_gates: int
    be_gates: int
    dead: bool  # the flag is missing on one side


def _hints(sections: list[_FlagSection]) -> str:
    return feature_flag_hints(
        flag_count=len(sections),
        fe_gate_count=sum(section.fe_gates for section in sections),
        be_gate_count=sum(section.be_gates for section in sections),
        has_dead_signal=any(section.dead for section in sections),
    )


def _flags_matching(adapter: KuzuAdapter, key: str) -> list[Any]:
    """The FeatureFlag rows ``(id, name, metadata)`` whose name matches ``key``. A failure is the caller's: without the
    flags there is no reply but an error."""
    match_clause, match_params = _build_key_match_clause(key, "flag", "key_match")
    cypher = (
        f"MATCH (flag:CodeNode) WHERE flag.kind = '{NodeKind.FEATURE_FLAG.value}' "
        f"AND {match_clause} "
        "RETURN flag.id, flag.name, flag.metadata"
    )
    return adapter.query(cypher, match_params)


def _flag_section(adapter: KuzuAdapter, flag_id: str, name: str, meta_str: str | None) -> _FlagSection:
    """The flag's header, its FE gated symbols (and what the components and hooks among them render), its BE gated
    symbols, and its dead signals. The header comes first, so a flag whose header can't be formatted fails before any of
    its queries is sent."""
    meta = _parse_metadata(meta_str)
    dead = bool(meta.get("fe_missing") or meta.get("be_missing"))
    lines = [_format_flag_header(name, meta)]
    fe_gates, be_gates = _gates(adapter, flag_id)
    rendering_ids = [gate["id"] for gate in fe_gates if gate["kind"] in _RENDERING_KINDS]
    renders = _renders(adapter, rendering_ids) if rendering_ids else {}
    for section in (_format_fe_section(fe_gates, renders), _format_be_section(be_gates)):
        if section:
            lines += ["", section]
    lines += ["", _format_dead_signals(meta)]
    return _FlagSection(lines, len(fe_gates), len(be_gates), dead)


def _gates(adapter: KuzuAdapter, flag_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The symbols the flag GATES, split into FE (repo "fe") and BE (every other repo, None included), in query order.
    A failed query is logged and gates nothing (the flag is still shown); a row of the wrong width raises."""
    cypher = (
        "MATCH (flag:CodeNode)-[g:CodeRelation]->(gated:CodeNode) "
        f"WHERE flag.id = $fid AND g.type = '{EdgeType.GATES.value}' "
        "RETURN gated.id, gated.name, gated.kind, gated.file_path, "
        "gated.start_line, gated.repo, g.metadata"
    )
    try:
        rows = adapter.query(cypher, {"fid": flag_id})
    except Exception:
        logger.exception("Failed to query GATES edges for flag=%s", flag_id)
        rows = []
    fe_gates: list[dict[str, Any]] = []
    be_gates: list[dict[str, Any]] = []
    for gated_id, gated_name, gated_kind, gated_fp, gated_line, gated_repo, gate_meta_str in rows:
        gate_meta = _parse_metadata(gate_meta_str)
        gate = {
            "id": gated_id,
            "name": gated_name,
            "kind": gated_kind,
            "file_path": gated_fp,
            "start_line": gated_line,
            "gate_type": gate_meta.get("gate_type", "unknown"),
            "variant": gate_meta.get("variant"),
        }
        (fe_gates if gated_repo == "fe" else be_gates).append(gate)
    return fe_gates, be_gates


def _renders(adapter: KuzuAdapter, gated_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    """What each gated component or hook RENDERS (one hop). A failed query is logged, and the children it read before
    failing stay in the reply."""
    cypher = (
        "MATCH (parent:CodeNode)-[r:CodeRelation]->(child:CodeNode) "
        f"WHERE parent.id IN $gated_ids AND r.type = '{EdgeType.RENDERS.value}' "
        "RETURN parent.id, child.name, child.kind"
    )
    renders: dict[str, list[dict[str, Any]]] = {}
    try:
        for parent_id, child_name, child_kind in adapter.query(cypher, {"gated_ids": gated_ids}):
            renders.setdefault(parent_id, []).append({"name": child_name, "kind": child_kind})
    except Exception:
        logger.exception("Failed to query RENDERS edges for gated components")
    return renders
