"""Agent augmentation: BM25 lookup + KuzuDB graph enrichment + context formatting.

Provides the core pipeline for the PreToolUse hook: extract query terms from
tool input, search the BM25 index, enrich top matches with graph context
(callers, callees, processes, community), and format as compact markdown.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_ref
from code_intel.mcp.staleness import check_staleness
from search.bm25 import BM25Index

logger = logging.getLogger(__name__)

# BM25 score threshold -- results below this are filtered out as noise.
_MIN_SCORE = 1.0

# Maximum enriched results to return (keeps context window reasonable).
_MAX_RESULTS = 5

# Generic bash commands that don't produce useful BM25 queries.
_SKIP_BASH_COMMANDS = frozenset(
    {
        "ls",
        "cd",
        "pwd",
        "echo",
        "cat",
        "head",
        "tail",
        "mkdir",
        "rm",
        "cp",
        "mv",
        "chmod",
        "chown",
        "touch",
    }
)


def extract_query(tool_name: str, tool_input: dict[str, Any]) -> str:
    """Extract searchable terms from tool input.

    Args:
        tool_name: The Claude Code tool name (Grep, Glob, Bash).
        tool_input: The tool's input parameters.

    Returns:
        A search query string, or empty string if nothing meaningful.
    """
    if tool_name == "Grep":
        return tool_input.get("pattern", "")

    if tool_name == "Glob":
        pattern = tool_input.get("pattern", "")
        # Split on * and /, keep tokens with len > 2 (exclude file extensions like .py)
        parts = [p for p in pattern.replace("*", " ").replace("/", " ").split() if len(p) > 2 and not p.startswith(".")]
        return " ".join(parts)

    if tool_name == "Bash":
        command = tool_input.get("command", "")
        tokens = command.strip().split()
        if not tokens:
            return ""
        if tokens[0] in _SKIP_BASH_COMMANDS:
            return ""
        return command

    return ""


def enrich_symbols(adapter: KuzuAdapter, symbol_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Enrich symbol IDs with graph context from KuzuDB.

    For each symbol, queries callers (top-3), callees (top-3), processes,
    community label, and basic node info (name, kind, file_path, start_line).

    Args:
        adapter: An initialized KuzuAdapter connected to the graph DB.
        symbol_ids: List of symbol node IDs to enrich.

    Returns:
        Dict mapping symbol_id to enrichment data.
    """
    enriched: dict[str, dict[str, Any]] = {}

    for sid in symbol_ids:
        # Node metadata
        node = adapter.find_node(sid)
        if node is None:
            continue

        # n.* returns columns in schema order:
        # id(0), name(1), kind(2), file_path(3), start_line(4), ...
        name = node[1]
        kind = node[2]
        file_path = node[3]
        start_line = node[4]

        # Top-3 callers (CALLS edges incoming, ordered by confidence DESC)
        callers = adapter.query(
            "MATCH (other:CodeNode)-[r:CodeRelation]->(target:CodeNode) "
            "WHERE target.id = $symbol_id AND r.type = 'CALLS' "
            "RETURN other.name ORDER BY r.confidence DESC LIMIT 3",
            {"symbol_id": sid},
        )

        # Top-3 callees (CALLS edges outgoing, ordered by confidence DESC)
        callees = adapter.query(
            "MATCH (source:CodeNode)-[r:CodeRelation]->(other:CodeNode) "
            "WHERE source.id = $symbol_id AND r.type = 'CALLS' "
            "RETURN other.name ORDER BY r.confidence DESC LIMIT 3",
            {"symbol_id": sid},
        )

        # Processes (STEP_IN_PROCESS edges)
        processes = adapter.query(
            "MATCH (sym:CodeNode)-[r:CodeRelation]->(proc:CodeNode) WHERE sym.id = $symbol_id AND r.type = 'STEP_IN_PROCESS' RETURN proc.name",
            {"symbol_id": sid},
        )

        # Community (MEMBER_OF edge, LIMIT 1)
        community = adapter.query(
            "MATCH (sym:CodeNode)-[r:CodeRelation]->(comm:CodeNode) WHERE sym.id = $symbol_id AND r.type = 'MEMBER_OF' RETURN comm.name LIMIT 1",
            {"symbol_id": sid},
        )

        enriched[sid] = {
            "name": name,
            "kind": kind,
            "file_path": file_path,
            "start_line": start_line,
            "callers": [row[0] for row in callers],
            "callees": [row[0] for row in callees],
            "processes": [row[0] for row in processes],
            "community": community[0][0] if community else None,
        }

    return enriched


def format_augmented_context(enriched: dict[str, dict[str, Any]]) -> str:
    """Format enriched symbol data as compact markdown context.

    Produces a "Code Intelligence" annotated block with per-symbol sections
    showing kind, callers, callees, processes, and community. Lines with
    empty data are omitted.

    Args:
        enriched: Dict mapping symbol_id to enrichment data (from enrich_symbols).

    Returns:
        Formatted markdown string.
    """
    if not enriched:
        return ""

    lines: list[str] = ["★ Code Intelligence ★", ""]

    for info in enriched.values():
        header = format_symbol_ref(info["name"], info["file_path"], info["start_line"])
        lines.append(f"### {header}")
        lines.append(f"- Kind: {info['kind']}")

        if info["callers"]:
            lines.append(f"- Callers: {', '.join(info['callers'])}")
        if info["callees"]:
            lines.append(f"- Callees: {', '.join(info['callees'])}")
        if info["processes"]:
            lines.append(f"- Processes: {', '.join(info['processes'])}")
        if info["community"]:
            lines.append(f"- Community: {info['community']}")

        lines.append("")

    return "\n".join(lines)


def augment_tool_call(event: dict[str, Any], project_dir: str) -> str | None:
    """Main entry point for the PreToolUse hook augmentation pipeline.

    Extracts query terms from tool input, runs BM25 search, enriches top
    matches with graph context, and returns formatted markdown. Degrades
    gracefully on any error (returns None).

    Args:
        event: The PreToolUse hook event JSON (tool_name, tool_input, cwd).
        project_dir: Path to the project root directory.

    Returns:
        Formatted context string to inject, or None if nothing to inject.
    """
    try:
        db_path = Path(project_dir) / ".code-intel" / "graph.db"
        bm25_path = Path(project_dir) / ".code-intel" / "bm25_index.json"

        # Graceful degradation: missing index -> one-time setup prompt (AGENT-004)
        if not bm25_path.exists() or not db_path.exists():
            marker = Path(project_dir) / ".code-intel" / ".hook_prompted"
            if not marker.exists():
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.touch()
                return "Code intelligence graph not found. Run `code-intel build` to enable."
            return None

        # Extract query from tool input
        query = extract_query(event.get("tool_name", ""), event.get("tool_input", {}))
        if not query:
            return None

        # BM25 search (AGENT-002)
        index = BM25Index.load(bm25_path)
        results = index.search(query, top_k=10)

        # Score threshold filtering
        relevant = [(doc_id, score) for doc_id, score in results if score >= _MIN_SCORE]
        if not relevant:
            return None
        relevant = relevant[:_MAX_RESULTS]

        # Staleness check (AGENT-005)
        staleness_banner = ""
        is_stale, commits_behind = check_staleness(project_dir, db_path)
        if is_stale:
            warned_marker = Path(project_dir) / ".code-intel" / ".staleness_warned"
            if not warned_marker.exists():
                warned_marker.touch()
                if commits_behind <= 20:
                    staleness_banner = f"Warning: Graph is {commits_behind} commits behind HEAD.\n\n"
                else:
                    staleness_banner = f"Warning: Graph is {commits_behind} commits behind HEAD. Consider running `code-intel build` to refresh.\n\n"

        # Graph enrichment (AGENT-003)
        adapter = KuzuAdapter(db_path)
        adapter.init_db()
        symbol_ids = [doc_id for doc_id, _ in relevant]
        enriched = enrich_symbols(adapter, symbol_ids)
        context = format_augmented_context(enriched)

        if not context:
            return None

        return staleness_banner + context

    except Exception:
        # Graceful degradation: never crash the hook
        logger.debug("augment_tool_call failed", exc_info=True)
        return None
