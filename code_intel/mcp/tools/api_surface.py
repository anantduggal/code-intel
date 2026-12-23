"""API surface mapping tool for the code-intelligence MCP server.

Provides bidirectional FE-to-BE endpoint mapping: given a path or FE module,
returns all FE API callers matched to their BE endpoint handlers, with orphan
detection for unmatched FE calls and uncalled BE endpoints. Packages that are
given an address but are not known as HTTP clients are named in one line.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, cast

from mcp.server.fastmcp import FastMCP

from code_intel.constants import UNLISTED_CLIENTS, EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.hints import api_surface_hints
from code_intel.mcp.scope import SCOPE_VALUES, ScopeType, build_scope_clause

logger = logging.getLogger(__name__)

# Cap on results to prevent excessive output
_MAX_ENDPOINTS = 50
# Packages the line about unlisted clients names, those with the most calls first; the rest are counted
_MAX_UNLISTED = 5


def _build_path_match_clause(
    path: str,
    node_alias: str,
    param_name: str,
) -> tuple[str, dict[str, str]]:
    """Build Cypher WHERE clause for path matching against node.name.

    Node names store ``"METHOD /v1/path"`` format, so we use CONTAINS
    on the path portion to match regardless of HTTP method.

    CONTAINS already matches anywhere in the name, so trailing ``*`` add
    nothing and are dropped: ``"/v1/invoice*"`` asks what ``"/v1/invoice"``
    asks, and a bare ``"*"`` matches every name. A ``*`` elsewhere in the
    path is matched literally.

    Args:
        path: URL path, optionally with trailing ``*`` (see above).
        node_alias: Cypher node alias (e.g. ``"ep"``).
        param_name: Cypher parameter name for the match value.

    Returns:
        Tuple of (clause_string, params_dict).
    """
    return (f"{node_alias}.name CONTAINS ${param_name}", {param_name: path.rstrip("*")})


def _names_file(module: str, file_path: str) -> bool:
    """Whether ``module`` is the file's path or its end, with or without the extension: ``cart``, ``api/cart.ts``."""
    asked = module.strip("/").split("/")
    return any(PurePosixPath(path).parts[-len(asked) :] == tuple(asked) for path in (file_path, str(PurePosixPath(file_path).with_suffix(""))))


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
                caller_ref = format_symbol_ref(caller["name"], caller["file_path"], caller.get("start_line"))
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


def _format_unlisted(unlisted: dict[str, dict[str, int]]) -> str:
    """One line for all packages in ``unlisted`` (package -> file -> calls) together, each with a file to look at."""
    ranked = sorted(unlisted.items(), key=lambda item: (-sum(item[1].values()), item[0]))
    named = []
    for package, files in ranked[:_MAX_UNLISTED]:
        calls, more = sum(files.values()), len(files) - 1
        where = min(files) + (f" and {more} more file{'s' if more > 1 else ''}" if more else "")
        named.append(f"`{package}` ({calls} call{'s' if calls > 1 else ''}: {where})")
    if len(ranked) > _MAX_UNLISTED:
        named.append(f"and {len(ranked) - _MAX_UNLISTED} more")
    return f"Given an address, but not known as HTTP clients, so their calls are not listed here: {', '.join(named)}."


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
        scope: str | None = None,
        include_hints: bool = True,
    ) -> str:
        """Map FE API callers to BE endpoint handlers with orphan detection.

        Args:
            path: URL path or wildcard (e.g. "/v1/invoices", "/v1/invoice*").
            module: The file whose requests to list: its path or the end of it, with or without extension ("api/cart").
            scope: Repo filter for the endpoints -- "fe", "be", or null (all repos, default).
            include_hints: Set false to suppress Next Steps section.

        Output: Matched FE-BE endpoint pairs, unmatched FE calls, uncalled BE endpoints, packages not known as clients.

        Related: context (explore a handler) | query (find endpoints)
        """
        try:
            if path:
                surface = _path_surface(adapter, path, _as_scope(scope))
            elif module:
                surface = _module_surface(adapter, module, _as_scope(scope))
            else:
                return staleness_header + "Error: Provide at least one of `path` or `module`."
        except _QueryFailed as failed:
            return staleness_header + str(failed)
        return _render(surface, staleness_header, include_hints)


def _as_scope(value: str | None) -> ScopeType:
    """The tool's free-text scope as ScopeType, by the test build_scope_clause makes: anything but fe or be is no
    filter."""
    return cast("ScopeType", value) if value in SCOPE_VALUES else None


class _QueryFailed(Exception):
    """A query the reply can't do without failed. The reply is the staleness header, then this message; the failure is
    logged where it is raised."""


@dataclass
class _Surface:
    """What one api_surface question found. Endpoints and FE calls are ``{name, file_path, start_line}`` dicts
    (endpoints also carry ``id``), in the order the queries returned them.

    The steps that fill it in place (``_add_fe_callers``, ``_add_endpoint_targets``) are the queries the reply can go on
    without. Filling in place keeps what such a query read before it broke partway, as the tool always has."""

    heading: str
    endpoints: list[dict[str, Any]] = field(default_factory=list)  # BE endpoints
    callers: dict[str, list[dict[str, Any]]] = field(default_factory=dict)  # endpoint id -> its FE callers
    unmatched_fe: list[dict[str, Any]] = field(default_factory=list)  # FE calls with no endpoint
    uncalled_be: list[dict[str, Any]] = field(default_factory=list)  # endpoints no FE call reaches
    unlisted: dict[str, dict[str, int]] = field(default_factory=dict)  # package not known as a client -> file -> calls


def _path_surface(adapter: KuzuAdapter, path: str, scope: ScopeType) -> _Surface:
    """The BE endpoints whose name contains ``path`` (in ``scope``, at most ``_MAX_ENDPOINTS``), the FE calls that reach
    them, the FE calls whose name contains ``path`` (in any repo) that reach none of those endpoints, and the endpoints
    no FE call reaches. A call to an endpoint outside the scope or past the cap counts as unmatched; so does every call
    when the callers query fails."""
    surface = _Surface(heading=f"## API Surface: {path}")
    surface.endpoints = _endpoints_matching(adapter, path, scope)
    ids = [ep["id"] for ep in surface.endpoints]
    callers = _add_fe_callers(adapter, ids, surface.callers) if ids else set()
    surface.unmatched_fe = _fe_calls_not_in(adapter, path, callers)
    surface.uncalled_be = [ep for ep in surface.endpoints if ep["id"] not in surface.callers]
    surface.unlisted = _unlisted_clients(adapter)
    return surface


def _endpoints_matching(adapter: KuzuAdapter, path: str, scope: ScopeType) -> list[dict[str, Any]]:
    """At most ``_MAX_ENDPOINTS`` Endpoint nodes. A failed query raises ``_QueryFailed`` (an error reply); a row of the
    wrong width raises out of the tool, as it always has."""
    match_clause, match_params = _build_path_match_clause(path, "ep", "path_match")
    scope_clause, scope_params = build_scope_clause("ep", scope, param_name="scope_ep")
    cypher = (
        f"MATCH (ep:CodeNode) WHERE ep.kind = '{NodeKind.ENDPOINT.value}' "
        f"AND {match_clause}{scope_clause} "
        f"RETURN ep.id, ep.name, ep.file_path, ep.start_line ORDER BY ep.file_path, ep.start_line, ep.id LIMIT {_MAX_ENDPOINTS}"
    )
    try:
        rows = adapter.query(cypher, {**match_params, **scope_params})
    except Exception:
        logger.exception("Failed to query endpoints for path=%s", path)
        raise _QueryFailed(f"Error: Failed to query endpoints for path '{path}'.") from None
    return [{"id": ep_id, "name": name, "file_path": fp, "start_line": line} for ep_id, name, fp, line in rows]


def _add_fe_callers(adapter: KuzuAdapter, endpoint_ids: list[str], callers: dict[str, list[dict[str, Any]]]) -> set[str]:
    """Add each endpoint's FE callers (CALLS_ENDPOINT) to ``callers``, and return the ids of those calls. If the query
    fails partway, the callers added so far stay, and no call counts as reaching an endpoint."""
    cypher = (
        "MATCH (api:CodeNode)-[r:CodeRelation]->(ep:CodeNode) "
        f"WHERE ep.id IN $ep_ids AND r.type = '{EdgeType.CALLS_ENDPOINT.value}' "
        "RETURN api.id, api.name, api.file_path, api.start_line, ep.id"
    )
    called: set[str] = set()
    try:
        for api_id, name, fp, line, ep_id in adapter.query(cypher, {"ep_ids": endpoint_ids}):
            callers.setdefault(ep_id, []).append({"name": name, "file_path": fp, "start_line": line})
            called.add(api_id)
    except Exception:
        logger.exception("Failed to query FE callers for endpoints")
        return set()
    return called


def _fe_calls_not_in(adapter: KuzuAdapter, path: str, called: set[str]) -> list[dict[str, Any]]:
    """The APICall nodes whose name contains ``path`` and that are not in ``called``. A failed query is logged; the
    calls found before it stay."""
    match_clause, match_params = _build_path_match_clause(path, "api", "api_path_match")
    cypher = (
        f"MATCH (api:CodeNode) WHERE api.kind = '{NodeKind.API_CALL.value}' "
        f"AND {match_clause} "
        "RETURN api.id, api.name, api.file_path, api.start_line"
    )
    unmatched: list[dict[str, Any]] = []
    try:
        for api_id, name, fp, line in adapter.query(cypher, match_params):
            if api_id not in called:
                unmatched.append({"name": name, "file_path": fp, "start_line": line})
    except Exception:
        logger.exception("Failed to query unmatched FE API calls")
    return unmatched


def _unlisted_clients(adapter: KuzuAdapter, module: str | None = None) -> dict[str, dict[str, int]]:
    """Package -> file -> calls, for the packages that are given an address but are not known as clients: in the files
    that ``module`` names, or in all. A failed query is logged; what was read before it stays."""
    cypher = (
        f"MATCH (f:CodeNode) WHERE f.kind = '{NodeKind.FILE.value}' AND f.metadata CONTAINS '\"{UNLISTED_CLIENTS}\"' "
        "RETURN f.file_path, f.metadata"
    )
    unlisted: dict[str, dict[str, int]] = {}
    try:
        for fp, metadata in adapter.query(cypher, {}):
            if module is None or _names_file(module, fp):
                for package, calls in json.loads(metadata)[UNLISTED_CLIENTS].items():
                    unlisted.setdefault(package, {})[fp] = calls
    except Exception:
        logger.exception("Failed to query packages not known as clients")
    return unlisted


def _module_surface(adapter: KuzuAdapter, module: str, scope: ScopeType) -> _Surface:
    """The APICall nodes in the files that ``module`` names, the endpoints (in ``scope``) they reach, and the calls that
    reach none. A module question has no "uncalled endpoints": it starts from the calls."""
    ids, calls = _module_calls(adapter, module)
    files = ", ".join(sorted({call["file_path"] for call in calls.values()}))
    surface = _Surface(heading=f"## API Surface: {module} ({files or 'no request found in a file of that name'})")
    reached = _add_endpoint_targets(adapter, module, ids, calls, scope, surface) if ids else set()
    surface.unmatched_fe = [call for api_id, call in calls.items() if api_id not in reached]
    surface.unlisted = _unlisted_clients(adapter, module)
    return surface


def _module_calls(adapter: KuzuAdapter, module: str) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """The module's APICall ids as returned (repeats kept), and each id's call. A failed query raises ``_QueryFailed``
    (an error reply); a row of the wrong width raises out of the tool, as it always has."""
    cypher = (
        f"MATCH (api:CodeNode) WHERE api.kind = '{NodeKind.API_CALL.value}' "
        "AND api.file_path CONTAINS $module "
        "RETURN api.id, api.name, api.file_path, api.start_line"
    )
    try:
        rows = [row for row in adapter.query(cypher, {"module": module.strip("/")}) if _names_file(module, row[2])]
    except Exception:
        logger.exception("Failed to query API calls in module=%s", module)
        raise _QueryFailed(f"Error: Failed to query API calls in module '{module}'.") from None
    ids: list[str] = [row[0] for row in rows]
    calls = {api_id: {"name": name, "file_path": fp, "start_line": line} for api_id, name, fp, line in rows}
    return ids, calls


def _add_endpoint_targets(
    adapter: KuzuAdapter,
    module: str,
    ids: list[str],
    calls: dict[str, dict[str, Any]],
    scope: ScopeType,
    surface: _Surface,
) -> set[str]:
    """Add the endpoints the calls reach (each once, in the order first reached) and their callers to ``surface``, and
    return the ids of the calls that reach one. If the query fails partway, what was added so far stays."""
    scope_clause, scope_params = build_scope_clause("ep", scope, param_name="scope_m")
    cypher = (
        "MATCH (api:CodeNode)-[r:CodeRelation]->(ep:CodeNode) "
        f"WHERE api.id IN $api_ids AND r.type = '{EdgeType.CALLS_ENDPOINT.value}'"
        f"{scope_clause} "
        "RETURN api.id, ep.id, ep.name, ep.file_path, ep.start_line"
    )
    reached: set[str] = set()
    try:
        seen: set[str] = set()
        for api_id, ep_id, name, fp, line in adapter.query(cypher, {"api_ids": ids, **scope_params}):
            reached.add(api_id)
            if ep_id not in seen:
                surface.endpoints.append({"id": ep_id, "name": name, "file_path": fp, "start_line": line})
                seen.add(ep_id)
            call = calls.get(api_id, {})
            caller = {
                "name": call.get("name", ""),
                "file_path": call.get("file_path", ""),
                "start_line": call.get("start_line"),
            }
            surface.callers.setdefault(ep_id, []).append(caller)
    except Exception:
        logger.exception("Failed to query CALLS_ENDPOINT targets for module=%s", module)
    return reached


def _render(surface: _Surface, staleness_header: str, include_hints: bool) -> str:
    """The reply: the staleness header (when there is one), the heading, the matched endpoints with their FE callers
    (when there are any), both orphan sections, the packages not known as clients (when there are any), then the next
    steps (unless ``include_hints`` is off)."""
    parts = [staleness_header] if staleness_header else []
    parts.append(surface.heading)
    if matched := _format_matched_endpoints(surface.endpoints, surface.callers):
        parts += ["", matched]
    parts += ["", _format_orphan_section(surface.unmatched_fe, surface.uncalled_be)]
    if surface.unlisted:
        parts += ["", _format_unlisted(surface.unlisted)]
    if include_hints:
        parts.append(
            api_surface_hints(
                match_count=len(surface.endpoints),
                unmatched_fe_count=len(surface.unmatched_fe),
                uncalled_be_count=len(surface.uncalled_be),
            )
        )
    return "\n".join(parts)
