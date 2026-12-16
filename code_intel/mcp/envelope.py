"""Error replies for the MCP tools: ``isError`` set, a status an agent can branch on, and the details as data.

A normal answer stays plain text. A reply that cannot answer becomes a ``CallToolResult`` with ``isError=True``,
the same human-readable text, and ``structuredContent = {"status": <Status>, ...}``. Before, every failure was
prose in a successful reply, so a client could not tell "no callers" from "no such symbol".
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from mcp.types import CallToolResult, TextContent


class Status(str, Enum):
    NOT_FOUND = "not_found"  # no symbol by that name or id
    AMBIGUOUS = "ambiguous_id"  # several symbols: pick one of the candidates
    NO_INDEX = "index_missing"  # the index this tool needs was not built
    REJECTED = "rejected"  # the input was refused (e.g. a non-read-only Cypher query)
    BAD_INPUT = "bad_input"  # the input could not be run as given


def tool_error(status: Status, text: str, **data: Any) -> CallToolResult:
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structuredContent={"status": status.value, **data},
        isError=True,
    )
