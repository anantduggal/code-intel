"""The ``sql`` tool: any other question about the graph, written in SQL by who asks.

Such a text can come from anywhere, so what it may do is not read from the text. The database decides it, action by
action, in a process of its own: :mod:`code_intel.question`.
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor

from code_intel.db import LARGEST_REPLY, GraphStore
from code_intel.question import line

DEFAULT_ROWS = 100
MOST_ROWS = 1000
#: One question at a time. The others wait here, and not in the threads that all tools share.
_ONE_AT_A_TIME = ThreadPoolExecutor(1, "sql")


def format_sql(store: GraphStore, query: str, staleness_header: str, limit: int = DEFAULT_ROWS) -> str:
    """The names of the columns, then the rows of *query*, each a JSON list on a line of its own. A table would be padded
    to its widest value, and a value may hold a line break or a bar. :class:`code_intel.db.BadQuestion` without an answer."""
    columns, rows, more = store.ask(query, max(1, min(limit, MOST_ROWS)))
    if not rows:
        return staleness_header + "No rows."
    lines = [line(row) for row in (columns, *rows)]
    if more:
        lines.append(
            f"There are more rows: these are the first {len(rows)}. A reply holds up to {MOST_ROWS} rows (`limit`) and "
            f"{LARGEST_REPLY >> 20} MB."
        )
    return staleness_header + "\n".join(lines)


async def answer_sql(store: GraphStore, query: str, staleness_header: str, limit: int = DEFAULT_ROWS) -> str:
    """:func:`format_sql` while the server answers others."""
    return await asyncio.get_running_loop().run_in_executor(_ONE_AT_A_TIME, format_sql, store, query, staleness_header, limit)
