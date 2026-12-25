"""MCP resource implementations for the code-intelligence server.

Provides five resources exposing graph metadata:
- repo://schema -- node/edge types and their properties
- repo://communities -- community list with metadata
- repo://processes -- process list with entry points
- repo://context -- repository overview with aggregate counts
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import SYMBOL_COLUMNS, GraphStore

logger = logging.getLogger(__name__)

_EDGE_SEMANTICS: dict[str, tuple[str, str, str]] = {
    "CONTAINS": (
        "File/folder structural containment",
        "Created by file_walker during directory traversal",
        "Always 1.0",
    ),
    "DEFINES": (
        "File defines a symbol (Function, Class, Method, Constant)",
        "Created by parser during AST symbol extraction",
        "Always 1.0",
    ),
    "IMPORTS": (
        "Module/symbol import statement; metadata call_at (or places) is where the name or module is written",
        "Created by import_resolver with 4-tier resolution",
        "1.0 direct resolved | 0.8 re-export/alias | 0.5 fuzzy match",
    ),
    "CALLS": (
        "Function/method invocation; a constructed class to the methods that making it runs (tier constructor_init). Metadata places: each "
        "call as [line, column] or [line], where there are several; else call_at and call_line",
        "Created by call_tracer from AST call-expression analysis",
        "1.0 same-file/import-resolved | 0.8 receiver method | 0.5 global fuzzy",
    ),
    "REFERENCES": (
        "A function or method used as a value, not called there: passed, stored, assigned or returned "
        "(Thread(target=f), {'GET': handler}, register(callback=f)); metadata places is where, or call_line if it is one. A property "
        "read runs its getter: it is not one. In TypeScript also a read of a module-level constant, and from the "
        "constant to the function that built its value (const api = make(); metadata built_by), and from who reads that value where it "
        "has no symbol (metadata by_another: the place names the value, not the function). In Python also from a def "
        "or class to what its header or decorators call, which the code that runs the statement calls (metadata built_by)",
        "Created by call_tracer, resolved as a call to the name would be, never by a fuzzy name match",
        "1.0 same-file/import-resolved | 0.8 receiver method",
    ),
    "EXTENDS": (
        "Class inheritance (concrete base class)",
        "Created by heritage analyzer from class definitions",
        "Always 1.0",
    ),
    "IMPLEMENTS": (
        "Protocol/interface implementation",
        "Created by heritage analyzer for Protocol bases only",
        "Always 1.0",
    ),
    "USES_TYPE": (
        "Type annotation reference in function/method signatures; metadata call_at (or places) is where",
        "Created by type_analyzer from parameter and return annotations",
        "Always 1.0",
    ),
    "MEMBER_OF": (
        "Symbol belongs to a detected community cluster",
        "Created by community detector using Louvain algorithm",
        "Always 1.0",
    ),
    "STEP_IN_PROCESS": (
        "Symbol is a step in an entry-point-to-handler process",
        "Created by process_detector via BFS from entry points",
        "Always 1.0",
    ),
    "COUPLED_WITH": (
        "Symbols frequently change together in git history",
        "Created by coupling analyzer from git co-change analysis",
        "Variable (Jaccard similarity 0.0-1.0)",
    ),
    "ROUTES_TO": (
        "HTTP/RPC endpoint routes to handler function",
        "Created by entry_points from decorator pattern matching (FastAPI, Temporal, Ray Serve)",
        "Always 1.0",
    ),
    "RENDERS": (
        "React component renders a child component in JSX",
        "Created by the TypeScript call tracer from the JSX tags that lead to a component of the project",
        "As a call's: 1.0 through names and imports, less where the target is not certain",
    ),
    "USES_HOOK": (
        "React component or hook calls a custom hook",
        "Created by the TypeScript call tracer from the calls of useX() in a component or a hook",
        "As a call's: 1.0 through names and imports, less where the target is not certain",
    ),
    "CALLS_ENDPOINT": (
        "A request that TypeScript code sends reaches an endpoint",
        "Created by api_client_mapper from the requests the call tracer finds, matched with the Endpoint nodes",
        "0.95 address written out, 0.85 with a computed parameter, 0.6 where something could not be read",
    ),
    "READS": (
        "Function/method takes the value of a Field (order.total); metadata lines holds every line, possible those that are "
        "less sure than the link. A read of a module-level constant is REFERENCES",
        "Created by each language from the written type of the object, or by following which objects can be there",
        "1.0 one class can be meant | 0.6 several can",
    ),
    "WRITES": (
        "Function/method sets a Field, a Constant or a variable of a module (order.total = 4, Order(total=4)); metadata lines "
        "holds every line, values the written expression at each",
        "Created by each language from the written type of the object, or by following which objects can be there",
        "1.0 one class can be meant | 0.6 several can",
    ),
}

#: Each runs as it stands. The names in them are only examples.
_EXAMPLE_QUERIES: list[tuple[str, str]] = [
    ("Find by name", "SELECT id, kind, file_path FROM CodeNode WHERE name = 'checkout'"),
    ("Find by kind", "SELECT id, name FROM CodeNode WHERE kind = 'Function' LIMIT 10"),
    ("Filter by repo", "SELECT id, name, kind FROM CodeNode WHERE repo = 'fe' LIMIT 10"),
    ("Direct callers", "SELECT source_id, confidence FROM CodeRelation JOIN CodeNode ON id = target_id WHERE type = 'CALLS' AND name = 'checkout'"),
    ("2-hop call chain", "SELECT far.source_id, far.confidence * near.confidence AS both FROM CodeRelation near JOIN CodeRelation far ON far.target_id = near.source_id JOIN CodeNode ON id = near.target_id WHERE near.type = 'CALLS' AND far.type = 'CALLS' AND name = 'checkout'"),
    ("Filter by call metadata", "SELECT source_id, target_id FROM CodeRelation WHERE type = 'CALLS' AND json_extract(metadata, '$.is_method')"),
    ("Entry point trace", "SELECT source_id, target_id FROM CodeRelation WHERE type = 'ROUTES_TO'"),
    ("Dead code check", "SELECT id, kind, json_extract(metadata, '$.dead_reason') AS reason FROM CodeNode WHERE reason IS NOT NULL"),
    ("Heritage chain", "SELECT source_id AS child, target_id AS parent FROM CodeRelation WHERE type = 'EXTENDS'"),
]


def _build_schema_markdown(adapter: GraphStore) -> str:
    """Build enriched graph schema markdown with semantics, counts, and examples.

    Returns a structured markdown document covering node kinds, edge types
    with semantic descriptions and confidence tiers, live counts, and
    example queries.
    """
    # Live count queries
    node_rows = adapter.query(
        "SELECT kind, count(*) FROM CodeNode GROUP BY kind",
    )
    edge_rows = adapter.query(
        "SELECT type, count(*) FROM Link GROUP BY type",
    )

    node_counts: dict[str, int] = {r[0]: int(r[1]) for r in node_rows} if node_rows else {}
    edge_counts: dict[str, int] = {r[0]: int(r[1]) for r in edge_rows} if edge_rows else {}
    total_nodes = sum(node_counts.values())
    total_edges = sum(edge_counts.values())

    lines: list[str] = ["# Graph Schema", ""]

    # -- Nodes section --
    lines.append(f"## Nodes (CodeNode) -- {total_nodes} total")
    lines.append(f"Properties: {SYMBOL_COLUMNS}")
    lines.append("")
    lines.append("### Node Kinds")
    for kind in NodeKind:
        count = node_counts.get(kind.value, 0)
        lines.append(f"- {kind.value}: {count}")
    lines.append("")

    # -- Edges section --
    lines.append(f"## Edges (CodeRelation) -- {total_edges} total")
    lines.append("Properties: source_id, target_id, type, confidence, metadata")
    lines.append("")
    lines.append("### Edge Types")
    for etype in EdgeType:
        count = edge_counts.get(etype.value, 0)
        meaning, source, confidence = _EDGE_SEMANTICS[etype.value]
        lines.append(f"**{etype.value}** ({count})")
        lines.append(f"  {meaning}")
        lines.append(f"  {source}")
        lines.append(f"  Confidence: {confidence}")
    lines.append("")

    # -- Example Queries section --
    lines.append("## Example Queries")
    for i, (title, sql) in enumerate(_EXAMPLE_QUERIES, 1):
        lines.append(f"**{i}. {title}**")
        lines.append("```sql")
        lines.append(sql)
        lines.append("```")

    return "\n".join(lines)


def _build_context_markdown(adapter: GraphStore, repo_name: str) -> str:
    """Build trimmed context markdown with repo name only (counts moved to schema)."""
    lines = ["# Repository Context", ""]
    lines.append(f"**Repository:** {repo_name}")
    return "\n".join(lines)


def register_resources(
    mcp: FastMCP,
    adapter: GraphStore,
    repo_path: str,
    db_path: Path | None,
) -> None:
    """Register all MCP resources on the FastMCP server instance.

    Args:
        mcp: The FastMCP server to register resources on.
        adapter: The stored graph.
        repo_path: Path to the git repository root.
        db_path: Path to the graph database.
    """

    @mcp.resource("repo://schema")
    async def schema_resource() -> str:
        """Full graph schema: node types, edge types, and their properties."""
        from code_intel.mcp.envelope import CONTRACT_VERSION, Status

        statuses = ", ".join(s.value for s in Status)
        return (
            f"contract: {CONTRACT_VERSION} (tool errors: isError + structuredContent.status in {statuses})\n\n"
            + _build_schema_markdown(adapter)
        )

    @mcp.resource("repo://communities")
    async def communities_resource() -> str:
        """List of detected communities with metadata."""
        rows = adapter.query(
            "SELECT id, name, metadata FROM CodeNode WHERE kind = 'Community' ORDER BY name, id",
        )
        if not rows:
            return "# Communities\n\nNo communities detected."

        lines = ["# Communities", ""]
        for row in rows:
            comm_id, comm_name, raw_metadata = row[0], row[1], row[2]
            metadata = json.loads(raw_metadata) if raw_metadata else {}
            member_count = metadata.get("member_count", "?")
            top_symbols = metadata.get("top_symbols", [])
            dominant_dirs = metadata.get("dominant_directories", [])

            lines.append(f"## {comm_name}")
            lines.append(f"- **ID:** {comm_id}")
            lines.append(f"- **Members:** {member_count}")
            if top_symbols:
                lines.append(f"- **Top symbols:** {', '.join(str(s) for s in top_symbols[:5])}")
            if dominant_dirs:
                lines.append(f"- **Directories:** {', '.join(str(d) for d in dominant_dirs[:3])}")
            lines.append("")
        return "\n".join(lines)

    @mcp.resource("repo://processes")
    async def processes_resource() -> str:
        """List of detected processes with entry points and step counts."""
        rows = adapter.query(
            "SELECT id, name, file_path, metadata FROM CodeNode WHERE kind = 'Process' ORDER BY name, id",
        )
        if not rows:
            return "# Processes\n\nNo processes detected."

        lines = ["# Processes", ""]
        for row in rows:
            proc_id, proc_name, file_path, raw_metadata = row[0], row[1], row[2], row[3]
            metadata = json.loads(raw_metadata) if raw_metadata else {}
            step_count = metadata.get("step_count", "?")
            entry_point = metadata.get("entry_point", "")

            lines.append(f"## {proc_name}")
            lines.append(f"- **ID:** {proc_id}")
            if file_path:
                lines.append(f"- **File:** {file_path}")
            lines.append(f"- **Steps:** {step_count}")
            if entry_point:
                lines.append(f"- **Entry point:** {entry_point}")
            lines.append("")
        return "\n".join(lines)

    @mcp.resource("repo://context")
    async def context_resource() -> str:
        """Repository overview: repo name (counts moved to repo://schema)."""
        repo_name = Path(repo_path).name if repo_path else "unknown"
        return _build_context_markdown(adapter, repo_name)
