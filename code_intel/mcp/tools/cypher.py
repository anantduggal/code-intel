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
Each final RETURN gets LIMIT 100 when it has no LIMIT, and a larger LIMIT becomes 1000 (``_inject_limit``).
"""

from __future__ import annotations

import re
from typing import Any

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
_LIMIT = re.compile(r"\bLIMIT\s+(\d+)", re.IGNORECASE)

_EXAMPLE = "Example: `MATCH (n:CodeNode) WHERE n.name = 'foo' RETURN n.id, n.name`"

_ERROR_SUGGESTIONS = (
    "**Suggestions:**\n"
    "- Check node/edge names: `CodeNode`, `CodeRelation`\n"
    "- Check property names: id, name, kind, file_path, start_line\n"
    "- Use the schema resource (`repo://schema`) for full reference\n"
)


def _quote_end(query: str, start: int, backslash_escapes: bool) -> int | None:
    """Index of the quote that closes the literal or backtick name opened at ``start``; None if it never closes.

    With ``backslash_escapes``, a backslash in a string literal (not in a backtick name) escapes the next character.
    A doubled quote (``'it''s'``) needs no rule of its own: closing one literal and opening the next blanks the same
    characters.
    """
    quote = query[start]
    escapes = backslash_escapes and quote != "`"
    j = start + 1
    while j < len(query) and query[j] != quote:
        j += 2 if escapes and query[j] == "\\" else 1
    return j if j < len(query) else None


def _non_code_end(query: str, start: int, backslash_escapes: bool) -> int | None:
    """End of the literal, backtick name or comment that opens at ``start``; ``start`` itself if none opens there;
    None if it never closes. A ``//`` comment ends before its newline."""
    if query[start] in "'\"`":
        end = _quote_end(query, start, backslash_escapes)
        return None if end is None else end + 1
    if query.startswith("//", start):
        end = query.find("\n", start)
        return len(query) if end == -1 else end
    if query.startswith("/*", start):
        end = query.find("*/", start + 2)
        return None if end == -1 else end + 2
    return start


def _non_code_spans(query: str, backslash_escapes: bool) -> list[tuple[int, int]] | None:
    """The (start, end) offsets of each string literal, backtick name and comment, in order; None if one never
    closes."""
    spans: list[tuple[int, int]] = []
    i = 0
    while i < len(query):
        end = _non_code_end(query, i, backslash_escapes)
        if end is None:
            return None
        if end > i:
            spans.append((i, end))
        i = max(end, i + 1)
    return spans


def _blank_non_code(query: str, backslash_escapes: bool) -> str | None:
    """The query with string literals, backtick names and comments blanked to spaces; None if one never closes.

    The result has the query's length, so an offset in it is the same offset in ``query``.
    """
    spans = _non_code_spans(query, backslash_escapes)
    return None if spans is None else _blanked(query, spans)


def _blanked(query: str, spans: list[tuple[int, int]]) -> str:
    """``query`` with each span blanked to spaces."""
    chars = list(query)
    for start, end in spans:
        chars[start:end] = " " * (end - start)
    return "".join(chars)


def _words(code: str) -> list[tuple[str, int]]:
    """Each word of ``code``, upper-cased, with its offset."""
    return [(m.group(0).upper(), m.start()) for m in _WORD.finditer(code)]


def _is_clause(code: str, start: int) -> bool:
    """Whether the word at ``start`` is a clause word, not a name (``n.set``, ``:Label``, ``$param``)."""
    return start == 0 or code[start - 1] not in ".:$"


def _clause_problem(code: str) -> str | None:
    """Why ``code`` (one reading of a query, non-code blanked) is not a single read-only query; None if it is."""
    if ";" in code.rstrip().rstrip(";"):
        return "more than one statement"
    words = _words(code)
    if not words or words[0][0] not in _READ_START:
        first = words[0][0] if words else "(nothing)"
        return f"starts with `{first}`: a query must start with MATCH, OPTIONAL MATCH, WITH, UNWIND or RETURN"
    for word, start in words:
        if word in _FORBIDDEN and _is_clause(code, start):
            return f"contains `{word}`: only reading clauses are allowed"
    return None


def validate_read_query(query: str) -> str | None:
    """None if ``query`` is a single read-only query; otherwise the reason it is rejected.

    The query is read twice, with and without backslash escapes in string literals, and must pass both readings, so
    a keyword that either reading puts outside a literal is found.
    """
    readings = [_blank_non_code(query, backslash_escapes) for backslash_escapes in (True, False)]
    codes = [code for code in readings if code is not None]
    if len(codes) < len(readings):
        return "unterminated string, name or comment"
    for code in codes:
        if problem := _clause_problem(code):
            return problem
    return None


def _rejection_message(query: str) -> str | None:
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
    """The query with its rows capped: LIMIT 100 on each final RETURN that has no LIMIT, 1000 for a larger one.

    The final RETURNs are the query's last RETURN and, in a UNION, the last RETURN of each part, since in Kuzu each
    part keeps its own LIMIT. Words count only in code as Kuzu reads it (with backslash escapes): a LIMIT inside a
    string literal or comment is text, and the LIMIT added here goes before a trailing comment.
    """
    spans = _non_code_spans(query, backslash_escapes=True)
    if spans is None:  # unreachable from the callers: validate_read_query rejects an unclosed literal first
        return query
    code = _blanked(query, spans)
    for start, end in reversed(_final_returns(code)):  # from the end, so earlier offsets stay valid
        query = _cap_return(query, code, spans, start, end)
    return query


def _final_returns(code: str) -> list[tuple[int, int]]:
    """Where each final RETURN starts, with the end of its part: one pair per part of a UNION, or one in all."""
    clauses = [(word, start) for word, start in _words(code) if _is_clause(code, start)]
    unions = [start for word, start in clauses if word == "UNION"]
    parts = zip([0, *unions], [*unions, len(code)])
    returns = [start for word, start in clauses if word == "RETURN"]
    return [(max((r for r in returns if start <= r < end), default=start), end) for start, end in parts]


def _cap_return(query: str, code: str, spans: list[tuple[int, int]], start: int, end: int) -> str:
    """``query`` with the rows of the RETURN at code[start:end] capped; offsets before ``start`` do not move."""
    found = _LIMIT.search(code, start, end)
    if found is None:
        at = _last_token_end(query, code, spans, start, end)
        if not query[at:].replace(";", "").strip():  # the end of the query, with no comment after: as before
            return query.rstrip().rstrip(";") + f" LIMIT {_DEFAULT_LIMIT}"
        return f"{query[:at]} LIMIT {_DEFAULT_LIMIT}{query[at:]}"
    if int(found.group(1)) <= _MAX_LIMIT:
        return query
    return query[: found.start(1)] + str(_MAX_LIMIT) + query[found.end(1) :]


def _last_token_end(query: str, code: str, spans: list[tuple[int, int]], start: int, end: int) -> int:
    """Offset just past the last token of code[start:end] that is code or a string literal or backtick name, so
    comments, whitespace and semicolons come after it."""
    literal_ends = [e for s, e in spans if start <= s < end and query[s] in "'\"`"]
    code_ends = [i + 1 for i in range(start, end) if not code[i].isspace() and code[i] != ";"]
    return max(literal_ends + code_ends, default=start)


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
    parts = [staleness_header] if staleness_header else []
    parts.append("# Cypher Query\n")
    rejection = _rejection_message(query_str)
    if rejection:
        parts.append(rejection)
        return "\n".join(parts)

    query_str = _inject_limit(query_str)
    parts.append(f"```cypher\n{query_str}\n```\n")
    try:
        # A read-only transaction too: the validator is one layer, not the only one.
        rows = adapter.query_read_only(query_str)
    except Exception as exc:  # noqa: BLE001 - the error goes back to the caller, with suggestions
        rows = []
        parts += [f"**Query error:** {exc!s}\n", _ERROR_SUGGESTIONS]
    else:
        parts += _rows_markdown(rows)
    if include_hints:
        parts.append(cypher_hints(len(rows)))
    return "\n".join(parts)


def _rows_markdown(rows: list[list[Any]]) -> list[str]:
    """The result rows as a table with columns numbered col_0, col_1, ...: the adapter returns rows without names."""
    if not rows:
        return ["No results.\n"]
    headers = [f"col_{i}" for i in range(len(rows[0]))]
    return [format_symbol_table([[str(cell) for cell in row] for row in rows], headers), ""]
