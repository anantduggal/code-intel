"""Shared markdown formatting helpers for MCP tool responses.

Provides consistent symbol reference formatting, compact markdown tables, and
count headers used across all three tools (query, context, impact).
"""

from __future__ import annotations

from typing import Any


def format_symbol_ref(name: str, file_path: str, start_line: int | None) -> str:
    """Format a symbol reference with file path and optional line number.

    Examples:
        >>> format_symbol_ref("handle_upload", "shop_app/api/upload.py", 45)
        'handle_upload [shop_app/api/upload.py:45]'
        >>> format_symbol_ref("UserModel", "models/user.py", None)
        'UserModel [models/user.py]'
    """
    if start_line is not None:
        return f"{name} [{file_path}:{start_line}]"
    return f"{name} [{file_path}]"


def format_symbol_table(rows: list[list[Any]], headers: list[str]) -> str:
    """Format rows as a compact markdown table.

    Args:
        rows: List of rows, each row a list of cell values.
        headers: Column header strings.

    Returns:
        A markdown table string.  Returns empty string if no rows.
    """
    if not rows:
        return ""

    str_rows = [[str(cell) for cell in row] for row in rows]
    col_widths = [len(h) for h in headers]
    for row in str_rows:
        for i, cell in enumerate(row):
            if i < len(col_widths):
                col_widths[i] = max(col_widths[i], len(cell))

    def _fmt_row(cells: list[str]) -> str:
        padded = [cell.ljust(col_widths[i]) if i < len(col_widths) else cell for i, cell in enumerate(cells)]
        return "| " + " | ".join(padded) + " |"

    lines = [
        _fmt_row(headers),
        "| " + " | ".join("-" * w for w in col_widths) + " |",
    ]
    for row in str_rows:
        lines.append(_fmt_row(row))

    return "\n".join(lines)


def qualified_name_of(node_id: str, fallback: str = "") -> str:
    """The name part of a ``file_path:Name:Kind`` id -- ``Cart.add_item`` for a method -- which tools accept back."""
    if node_id.count(":") >= 2:
        return node_id.rsplit(":", 1)[0].split(":", 1)[1]
    return fallback or node_id


def format_total_header(label: str, total: int, shown: int) -> str:
    """``## Callers (12)``, or ``## Callers (12, showing 10)`` when the list is cut: the count is always the total."""
    return f"## {label} ({total})" if shown >= total else f"## {label} ({total}, showing {shown})"


def format_count_header(label: str, count: int, truncated: bool = False) -> str:
    """Format a section header with count information.

    Args:
        label: Section label (e.g. "Callers").
        count: Number of items shown.
        truncated: Whether the results were capped at the display limit.

    Returns:
        A markdown H2 header with counts.

    Examples:
        >>> format_count_header("Callers", 10, truncated=True)
        '## Top 10 Callers'
        >>> format_count_header("Callers", 5)
        '## Callers (5)'
    """
    if truncated:
        return f"## Top {count} {label}"
    return f"## {label} ({count})"


def stable_key(sym: dict) -> tuple:
    """One order for every symbol list the tools print: nearest hop first, then most certain, then path:line, then
    id. Query results come back in storage order, which differs between builds of the same graph; without a total
    order, equal-confidence ties (and which of them survive a LIMIT) leak that into the answer."""
    return (
        sym.get("depth") or 0,
        -(sym.get("path_confidence", sym.get("confidence")) or 0.0),
        sym.get("file_path") or "",
        sym.get("start_line") or 0,
        sym.get("id") or sym.get("name") or "",
    )

