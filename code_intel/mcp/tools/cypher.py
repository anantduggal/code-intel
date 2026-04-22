"""Cypher tool implementation for the code-intelligence MCP server.

Executes read-only Cypher queries against the knowledge graph with two-layer
safety: keyword rejection (fast fail) and KuzuDB read-only transactions
(database-level backup).  Auto-injects LIMIT when missing and caps at 1000.
"""

from __future__ import annotations

import re

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_table
from code_intel.mcp.hints import cypher_hints

_WRITE_KEYWORDS = frozenset({"CREATE", "DELETE", "SET", "MERGE", "REMOVE", "DROP", "ALTER"})
_DEFAULT_LIMIT = 100
_MAX_LIMIT = 1000


def _reject_write_keywords(query: str) -> str | None:
    """Fast-fail: return error message if query contains write keywords.

    Returns None if the query is safe, or an error string explaining the
    rejection with a read-only alternative suggestion.
    """
    upper = query.upper()
    for kw in _WRITE_KEYWORDS:
        if re.search(rf"\b{kw}\b", upper):
            return (
                f"**Query rejected:** contains `{kw}`. "
                "This tool only supports read-only queries.\n\n"
                "**Suggestion:** Use MATCH ... RETURN to read data. "
                f"Example: `MATCH (n:CodeNode) WHERE n.name = 'foo' RETURN n.id, n.name`"
            )
    return None


def _inject_limit(query: str) -> str:
    """Ensure query has a LIMIT clause, defaulting to 100 and capping at 1000.

    If no LIMIT is present, appends ``LIMIT 100``.  If LIMIT exists with a
    value greater than 1000, replaces it with 1000.
    """
    upper = query.upper()
    limit_match = re.search(r"\bLIMIT\s+(\d+)", upper)
    if limit_match:
        value = int(limit_match.group(1))
        if value > _MAX_LIMIT:
            start, end = limit_match.span(1)
            query = query[:start] + str(_MAX_LIMIT) + query[end:]
        return query
    return query.rstrip().rstrip(";") + f" LIMIT {_DEFAULT_LIMIT}"


def format_cypher(
    adapter: KuzuAdapter,
    query_str: str,
    staleness_header: str,
    include_hints: bool = True,
) -> str:
    """Execute a read-only Cypher query and format results as markdown.

    Args:
        adapter: KuzuAdapter for Cypher graph queries.
        query_str: The Cypher query to execute.
        staleness_header: Pre-formatted staleness warning (may be empty).
        include_hints: Include the Next Steps hint section (default True).

    Returns:
        Structured markdown with query results table and next-step hints.
    """
    parts: list[str] = []

    if staleness_header:
        parts.append(staleness_header)

    # Layer 1: Keyword rejection
    rejection = _reject_write_keywords(query_str)
    if rejection:
        parts.append("# Cypher Query\n")
        parts.append(rejection)
        return "\n".join(parts)

    # Layer 2: LIMIT injection
    query_str = _inject_limit(query_str)

    # Layer 3: Read-only execution
    parts.append("# Cypher Query\n")
    parts.append(f"```cypher\n{query_str}\n```\n")

    try:
        rows = adapter.query_read_only(query_str)
    except Exception as exc:
        error_msg = str(exc)
        parts.append(f"**Query error:** {error_msg}\n")
        parts.append(
            "**Suggestions:**\n"
            "- Check node/edge names: `CodeNode`, `CodeRelation`\n"
            "- Check property names: id, name, kind, file_path, start_line\n"
            "- Use the schema resource (`repo://schema`) for full reference\n"
        )
        if include_hints:
            parts.append(cypher_hints(0))
        return "\n".join(parts)

    if not rows:
        parts.append("No results.\n")
        if include_hints:
            parts.append(cypher_hints(0))
        return "\n".join(parts)

    # Format as markdown table with numbered column headers
    col_count = len(rows[0])
    headers = [f"col_{i}" for i in range(col_count)]

    table_rows = [[str(cell) for cell in row] for row in rows]
    parts.append(format_symbol_table(table_rows, headers))
    parts.append("")

    # Next-step hints
    if include_hints:
        parts.append(cypher_hints(len(rows)))

    return "\n".join(parts)
