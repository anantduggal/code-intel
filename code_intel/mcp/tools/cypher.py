"""Cypher tool implementation for the code-intelligence MCP server.

The tool runs agent-written Cypher, so it is an attack surface. Kuzu's read-only database and read-only
transactions stop graph writes, but not ``LOAD FROM '<file>'`` (reads any file) or ``COPY (...) TO '<file>'`` (writes
one). So every query first passes ``validate_read_query``:

- it must start with a reading clause (MATCH, OPTIONAL MATCH, WITH, UNWIND, RETURN);
- it must hold one statement;
- no clause outside the reading set may appear anywhere: LOAD, COPY, CALL, ATTACH, INSTALL, EXPORT, IMPORT,
  CREATE, MERGE, SET, DELETE, DROP, ALTER, and so on.

String literals and comments are skipped the way the openCypher lexer reads them. A keyword hidden by any reading
of an escape is still found. The query then runs in a read-only transaction on a database opened read-only.
LIMIT is injected when missing and capped at 1000.
"""

from __future__ import annotations

import re

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_table
from code_intel.mcp.hints import cypher_hints

_DEFAULT_LIMIT = 100
_MAX_LIMIT = 1000

#: A query must start with one of these.
_READ_START = frozenset({"MATCH", "OPTIONAL", "WITH", "UNWIND", "RETURN"})

#: Clauses (and clause words) that may not appear anywhere: writes, file access, procedures, extensions, admin.
_FORBIDDEN = frozenset({
    "LOAD", "COPY", "CALL", "ATTACH", "DETACH", "INSTALL", "UNINSTALL", "EXTENSION", "EXPORT", "IMPORT", "USE",
    "CREATE", "MERGE", "SET", "DELETE", "REMOVE", "DROP", "ALTER", "TRUNCATE", "FOREACH",
    "BEGIN", "COMMIT", "ROLLBACK", "CHECKPOINT", "TRANSACTION", "PROJECT", "YIELD", "FROM", "EXPLAIN", "PROFILE",
})

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_EXAMPLE = "Example: `MATCH (n:CodeNode) WHERE n.name = 'foo' RETURN n.id, n.name`"


def _code_parts(query: str, backslash_escapes: bool) -> list[str] | None:
    """The query with string literals, backtick names and comments removed; None if a literal is unterminated."""
    out: list[str] = []
    i, n = 0, len(query)
    while i < n:
        c = query[i]
        if c in "'\"`":
            j = i + 1
            while j < n:
                if backslash_escapes and c != "`" and query[j] == "\\":
                    j += 2
                    continue
                if query[j] == c:
                    if j + 1 < n and query[j + 1] == c:  # doubled quote
                        j += 2
                        continue
                    break
                j += 1
            if j >= n:
                return None
            out.append(" ")
            i = j + 1
        elif query.startswith("//", i):
            j = query.find("\n", i)
            i = n if j == -1 else j
            out.append(" ")
        elif query.startswith("/*", i):
            j = query.find("*/", i + 2)
            if j == -1:
                return None
            out.append(" ")
            i = j + 2
        else:
            out.append(c)
            i += 1
    return ["".join(out)]


def validate_read_query(query: str) -> str | None:
    """None if ``query`` is a single read-only query; otherwise the reason it is rejected."""
    readings = [_code_parts(query, True), _code_parts(query, False)]
    if any(r is None for r in readings):
        return "unterminated string, name or comment"
    for (code,) in readings:  # type: ignore[misc]
        body = code.strip().rstrip(";").strip()
        if ";" in body:
            return "more than one statement"
        words = [
            (m.group(0).upper(), code[m.start() - 1] if m.start() else " ")
            for m in _WORD.finditer(code)
        ]
        if not words or words[0][0] not in _READ_START:
            first = words[0][0] if words else "(nothing)"
            return f"starts with `{first}`: a query must start with MATCH, OPTIONAL MATCH, WITH, UNWIND or RETURN"
        for word, before in words:
            # n.set / :Label / $param are names, not clauses
            if word in _FORBIDDEN and before not in ".:$":
                return f"contains `{word}`: only reading clauses are allowed"
    return None


def _reject_write_keywords(query: str) -> str | None:
    """Markdown rejection message for a query that is not a single read-only query; None when it is allowed."""
    reason = validate_read_query(query)
    if reason is None:
        return None
    return (
        f"**Query rejected:** {reason}. This tool runs read-only queries "
        "(MATCH / OPTIONAL MATCH / WITH / UNWIND / WHERE / RETURN / ORDER BY / SKIP / LIMIT).\n\n"
        f"**Suggestion:** Use MATCH ... RETURN to read data. {_EXAMPLE}"
    )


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
    except Exception as exc:  # noqa: BLE001 - the error goes back to the caller, with suggestions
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
