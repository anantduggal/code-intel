"""MCP resource implementations for the code-intelligence server.

Provides five resources exposing graph metadata:
- repo://schema -- node/edge types and their properties
- repo://communities -- community list with metadata
- repo://processes -- process list with entry points
- repo://staleness -- index freshness status
- repo://context -- repository overview with aggregate counts
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.mcp.staleness import check_staleness

logger = logging.getLogger(__name__)

_NODE_PROPERTIES = (
    "id STRING PRIMARY KEY, name STRING, kind STRING, file_path STRING, "
    "start_line INT64, end_line INT64, docstring STRING, size_bytes INT64, "
    "line_count INT64, qualified_name STRING, decorators STRING, "
    "parameters STRING, is_async BOOLEAN, is_test BOOLEAN, "
    "source STRING, repo STRING, metadata STRING"
)

_EDGE_PROPERTIES = "type STRING, confidence DOUBLE, metadata STRING"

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
        "Module/symbol import statement",
        "Created by import_resolver with 4-tier resolution",
        "1.0 direct resolved | 0.8 re-export/alias | 0.5 fuzzy match",
    ),
    "CALLS": (
        "Function/method invocation; a constructed class to the __init__ it runs (tier constructor_init)",
        "Created by call_tracer from AST call-expression analysis",
        "1.0 same-file/import-resolved | 0.8 receiver method | 0.5 global fuzzy",
    ),
    "REFERENCES": (
        "A function or method used as a value, not called there: passed, stored, assigned or returned "
        "(Thread(target=f), {'GET': handler}, register(callback=f)); metadata call_line is where. A property "
        "read runs its getter: it is not one. In TypeScript also a read of a module-level constant, and from the "
        "constant to the function that built its value (const api = make(); metadata built_by)",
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
        "Type annotation reference in function/method signatures",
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
        "Created by ts_parser from JSX tree analysis (Phase 37)",
        "Always 1.0",
    ),
    "USES_HOOK": (
        "React component or hook calls a custom hook",
        "Created by ts_parser from hook call expression analysis (Phase 37)",
        "Always 1.0",
    ),
    "GATES": (
        "Feature flag gates a component/hook/function (controls what code runs when flag is on/off)",
        "Created by feature_flag_detector from useFeatureFlag/FlagExperiment call analysis (Phase 39)",
        "Always 1.0",
    ),
    "SAME_FLAG": (
        "Cross-repo link between FeatureFlag node and BE FlagExperiment enum class",
        "Created by feature_flag_detector when same flag key exists on both FE and BE (Phase 39)",
        "Always 1.0",
    ),
    "CALLS_ENDPOINT": (
        "FE API call targets a BE endpoint (request.get/post -> FastAPI/Flask route handler)",
        "Created by api_client_mapper from FE request.* call analysis matched to BE Endpoint nodes (Phase 40)",
        "0.95 static URL, 0.85 template URL",
    ),
}

_EXAMPLE_QUERIES: list[tuple[str, str]] = [
    ("Find by name", "MATCH (n:CodeNode) WHERE n.name = $name RETURN n.id, n.kind, n.file_path"),
    ("Find by kind", "MATCH (n:CodeNode) WHERE n.kind = 'Function' RETURN n.id, n.name LIMIT 10"),
    ("Filter by repo", "MATCH (n:CodeNode) WHERE n.repo = 'fe' RETURN n.id, n.name, n.kind LIMIT 10"),
    ("Direct callers", "MATCH (caller)-[r:CodeRelation]->(n) WHERE n.id = $id AND r.type = 'CALLS' RETURN caller.id, caller.name, r.confidence"),
    ("2-hop call chain", "MATCH (a)-[r1:CodeRelation]->(b)-[r2:CodeRelation]->(n) WHERE n.id = $id AND r1.type = 'CALLS' AND r2.type = 'CALLS' RETURN a.id, a.name, r1.confidence * r2.confidence AS cumulative_conf"),
    ("Filter by call metadata", "MATCH ()-[r:CodeRelation]->(n) WHERE r.type = 'CALLS' AND r.metadata CONTAINS '\"is_method\":true' RETURN n.id, n.name"),
    ("Entry point trace", "MATCH (ep)-[r:CodeRelation]->(handler) WHERE r.type = 'ROUTES_TO' RETURN ep.id, ep.name, handler.id"),
    ("Dead code check", "MATCH (n:CodeNode) WHERE n.metadata CONTAINS '\"dead_reason\"' RETURN n.id, n.name, n.kind"),
    ("Heritage chain", "MATCH (child)-[r:CodeRelation]->(parent) WHERE r.type = 'EXTENDS' RETURN child.id, child.name, parent.id, parent.name"),
]


def _build_schema_markdown(adapter: KuzuAdapter) -> str:
    """Build enriched graph schema markdown with semantics, counts, and examples.

    Returns a structured markdown document covering node kinds, edge types
    with semantic descriptions and confidence tiers, live counts, and
    example Cypher queries.
    """
    # Live count queries
    node_rows = adapter.query(
        "MATCH (n:CodeNode) RETURN n.kind, count(n) ORDER BY count(n) DESC",
    )
    edge_rows = adapter.query(
        "MATCH ()-[r:CodeRelation]->() RETURN r.type, count(r) ORDER BY count(r) DESC",
    )

    node_counts: dict[str, int] = {r[0]: int(r[1]) for r in node_rows} if node_rows else {}
    edge_counts: dict[str, int] = {r[0]: int(r[1]) for r in edge_rows} if edge_rows else {}
    total_nodes = sum(node_counts.values())
    total_edges = sum(edge_counts.values())

    lines: list[str] = ["# Graph Schema", ""]

    # -- Nodes section --
    lines.append(f"## Nodes (CodeNode) -- {total_nodes} total")
    lines.append(f"Properties: {_NODE_PROPERTIES}")
    lines.append("")
    lines.append("### Node Kinds")
    for kind in NodeKind:
        count = node_counts.get(kind.value, 0)
        lines.append(f"- {kind.value}: {count}")
    lines.append("")

    # -- Edges section --
    lines.append(f"## Edges (CodeRelation) -- {total_edges} total")
    lines.append(f"Properties: {_EDGE_PROPERTIES}")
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
    for i, (title, cypher) in enumerate(_EXAMPLE_QUERIES, 1):
        lines.append(f"**{i}. {title}**")
        lines.append("```cypher")
        lines.append(cypher)
        lines.append("```")

    return "\n".join(lines)


def _build_context_markdown(adapter: KuzuAdapter, repo_name: str) -> str:
    """Build trimmed context markdown with repo name only (counts moved to schema)."""
    lines = ["# Repository Context", ""]
    lines.append(f"**Repository:** {repo_name}")
    return "\n".join(lines)


def register_resources(
    mcp: FastMCP,
    adapter: KuzuAdapter,
    repo_path: str,
    db_path: Path | None,
) -> None:
    """Register all MCP resources on the FastMCP server instance.

    Args:
        mcp: The FastMCP server to register resources on.
        adapter: KuzuAdapter for Cypher graph queries.
        repo_path: Path to the git repository root.
        db_path: Path to the KuzuDB database directory.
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
            "MATCH (comm:CodeNode) WHERE comm.kind = 'Community' RETURN comm.id, comm.name, comm.metadata ORDER BY comm.name, comm.id",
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
            "MATCH (proc:CodeNode) WHERE proc.kind = 'Process' RETURN proc.id, proc.name, proc.file_path, proc.metadata ORDER BY proc.name, proc.id",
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

    @mcp.resource("repo://staleness")
    async def staleness_resource() -> str:
        """Index freshness: commits behind, changed files since last index."""
        if not db_path:
            return "# Staleness\n\nNo database path configured."

        is_stale, commits_behind = check_staleness(repo_path, db_path)

        lines = ["# Index Staleness", ""]
        lines.append(f"- **Commits behind HEAD:** {commits_behind}")
        lines.append(f"- **Stale:** {'Yes' if is_stale else 'No'}")

        # Read last indexed commit from metadata
        from code_intel.freshness.revisions import graph_dir

        metadata_path = graph_dir(db_path) / "metadata.json"
        if metadata_path.exists():
            try:
                with open(metadata_path) as f:
                    metadata = json.load(f)
                last_sha = metadata.get("last_indexed_commit", "unknown")
                lines.append(f"- **Last indexed commit:** {last_sha}")
            except (json.JSONDecodeError, OSError):
                lines.append("- **Last indexed commit:** (error reading metadata)")
        else:
            lines.append("- **Last indexed commit:** (no metadata file)")

        # List changed files since last index
        if commits_behind > 0 and metadata_path.exists():
            try:
                with open(metadata_path) as f:
                    metadata = json.load(f)
                last_sha = metadata.get("last_indexed_commit")
                if last_sha:
                    result = subprocess.run(
                        ["git", "diff", "--name-only", f"{last_sha}..HEAD"],
                        cwd=repo_path,
                        capture_output=True,
                        text=True,
                        timeout=30,
                    )
                    if result.returncode == 0:
                        changed = [f for f in result.stdout.strip().splitlines() if f]
                        if changed:
                            lines.append("")
                            lines.append(f"### Changed Files ({len(changed)})")
                            for fpath in changed[:50]:
                                lines.append(f"- {fpath}")
                            if len(changed) > 50:
                                lines.append(f"- ...and {len(changed) - 50} more")
            except (json.JSONDecodeError, OSError, subprocess.SubprocessError):
                pass

        return "\n".join(lines)

    @mcp.resource("repo://context")
    async def context_resource() -> str:
        """Repository overview: repo name (counts moved to repo://schema)."""
        repo_name = Path(repo_path).name if repo_path else "unknown"
        return _build_context_markdown(adapter, repo_name)
