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
    "source STRING, metadata STRING"
)

_EDGE_PROPERTIES = "type STRING, confidence DOUBLE, metadata STRING"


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
        lines = ["# Graph Schema", ""]
        lines.append("## Node: CodeNode")
        lines.append(f"Properties: {_NODE_PROPERTIES}")
        lines.append("")
        lines.append("### Node Kinds")
        for kind in NodeKind:
            lines.append(f"- {kind.value}")
        lines.append("")
        lines.append("## Edge: CodeRelation")
        lines.append("FROM CodeNode TO CodeNode")
        lines.append(f"Properties: {_EDGE_PROPERTIES}")
        lines.append("")
        lines.append("### Edge Types")
        for etype in EdgeType:
            lines.append(f"- {etype.value}")
        return "\n".join(lines)

    @mcp.resource("repo://communities")
    async def communities_resource() -> str:
        """List of detected communities with metadata."""
        rows = adapter.query(
            "MATCH (comm:CodeNode) WHERE comm.kind = 'Community' RETURN comm.id, comm.name, comm.metadata ORDER BY comm.name",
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
            "MATCH (proc:CodeNode) WHERE proc.kind = 'Process' RETURN proc.id, proc.name, proc.file_path, proc.metadata ORDER BY proc.name",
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
        metadata_path = Path(db_path).parent / "metadata.json"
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
        """Repository overview: symbol counts, edge counts, repo name."""
        repo_name = Path(repo_path).name if repo_path else "unknown"

        lines = ["# Repository Context", ""]
        lines.append(f"**Repository:** {repo_name}")
        lines.append("")

        # Node counts by kind
        node_rows = adapter.query(
            "MATCH (n:CodeNode) RETURN n.kind, count(n) ORDER BY count(n) DESC",
        )
        if node_rows:
            total_nodes = sum(int(r[1]) for r in node_rows)
            lines.append(f"## Symbols ({total_nodes} total)")
            for r in node_rows:
                lines.append(f"- **{r[0]}:** {r[1]}")
            lines.append("")

        # Edge counts by type
        edge_rows = adapter.query(
            "MATCH ()-[r:CodeRelation]->() RETURN r.type, count(r) ORDER BY count(r) DESC",
        )
        if edge_rows:
            total_edges = sum(int(r[1]) for r in edge_rows)
            lines.append(f"## Relationships ({total_edges} total)")
            for r in edge_rows:
                lines.append(f"- **{r[0]}:** {r[1]}")
            lines.append("")

        if not node_rows and not edge_rows:
            lines.append("No data in graph. Run the build pipeline first.")

        return "\n".join(lines)
