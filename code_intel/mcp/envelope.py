"""Error replies for the MCP tools: ``isError`` set, a status an agent can branch on, and the details as data.

A normal answer stays plain text. A reply that cannot answer becomes a ``CallToolResult`` with ``isError=True``,
the same human-readable text, and ``structuredContent = {"status": <Status>, ...}``. Before, every failure was
prose in a successful reply, so a client could not tell "no callers" from "no such symbol".
"""

from __future__ import annotations

from enum import Enum
from typing import Any

from mcp.types import CallToolResult, TextContent

#: Version of this reply contract, stated in repo://schema. Bump it when a status is renamed or removed.
CONTRACT_VERSION = 1


class Status(str, Enum):
    """Why a tool could not answer: the ``status`` of an error reply's structured content. The values are part of the
    reply contract (``CONTRACT_VERSION``)."""

    NOT_FOUND = "not_found"  # no symbol by that name or id
    AMBIGUOUS = "ambiguous_id"  # several symbols: pick one of the candidates
    NO_INDEX = "index_missing"  # the index this tool needs was not built
    REJECTED = "rejected"  # the input was refused (e.g. a non-read-only Cypher query)
    BAD_INPUT = "bad_input"  # the input could not be run as given
    BAD_REF = "bad_ref"  # a git ref that is not a commit, branch, tag or range of them
    NO_REPO = "no_repository"  # the server's folder is in no git repository, so no tool that reads git can answer


def ref_error(repo_path: str, ref: str | None) -> CallToolResult | None:
    """A bad_ref error for a git ref that does not resolve (or would be read as an option), else None."""
    from code_intel.gitref import BadRef, NotARepository, bad_ref_message, check_ref

    if ref is None:
        return None
    try:
        check_ref(repo_path, ref)
    except BadRef as exc:
        status = Status.NO_REPO if isinstance(exc, NotARepository) else Status.BAD_REF
        return tool_error(status, bad_ref_message(exc).strip(), ref=ref, reason=str(exc))
    return None


def text_of(reply: str | CallToolResult) -> str:
    """The words of a reply, an error's too."""
    return reply if isinstance(reply, str) else "\n".join(block.text for block in reply.content if isinstance(block, TextContent))


def tool_error(status: Status, text: str, **data: Any) -> CallToolResult:
    """An error reply: ``text`` as its content, ``{"status": status.value, **data}`` as its structured content, ``isError``
    set."""
    return CallToolResult(
        content=[TextContent(type="text", text=text)],
        structuredContent={"status": status.value, **data},
        isError=True,
    )
