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


def format_count_header(label: str, showing: int, total: int) -> str:
    """Format a section header with count information.

    Args:
        label: Section label (e.g. "Callers").
        showing: Number of items shown.
        total: Total number of items.

    Returns:
        A markdown H2 header with counts.

    Examples:
        >>> format_count_header("Callers", 10, 23)
        '## Callers (23 total, showing top 10)'
        >>> format_count_header("Callers", 5, 5)
        '## Callers (5)'
    """
    if showing == total:
        return f"## {label} ({total})"
    return f"## {label} ({total} total, showing top {showing})"
