"""The advanced tools on the MCP server: opt-in, so the default tool surface stays small.

Every tool definition is sent to the model on every request, so these are served only when asked for, by name or
as the group ``advanced``, in either place:

    CODE_INTEL_TOOLS=core,trace             # environment (the same variable the core surface reads)
    CODE_INTEL_TOOLS=core,advanced          # every advanced tool

    # .code-intel.toml at the repository root
    [mcp]
    tools = ["trace"]                       # or ["advanced"]

``all`` in ``CODE_INTEL_TOOLS`` turns them on too. Names this module does not own are ignored here (the core
surface handles them).
"""

from __future__ import annotations

import logging
import os
import tomllib
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.advanced import ADVANCED_TOOLS
from code_intel.advanced.budget import DEFAULT_TOKEN_BUDGET

if TYPE_CHECKING:
    from code_intel.db import KuzuAdapter

logger = logging.getLogger(__name__)

ENV_VAR = "CODE_INTEL_TOOLS"
GROUP = "advanced"
_CONFIG = ".code-intel.toml"


def _names(raw: Iterable[str]) -> set[str]:
    return {n.strip() for n in raw if n and n.strip()}


def config_tools(repo_path: str | Path | None) -> set[str]:
    """Tool names from ``[mcp] tools`` in the repository's ``.code-intel.toml`` (empty when absent or unreadable)."""
    if not repo_path:
        return set()
    path = Path(repo_path) / _CONFIG
    if not path.is_file():
        return set()
    try:
        with path.open("rb") as fh:
            tools = (tomllib.load(fh).get("mcp") or {}).get("tools") or []
    except (OSError, tomllib.TOMLDecodeError) as exc:
        logger.warning("%s: cannot read [mcp] tools (%s)", path, exc)
        return set()
    if isinstance(tools, str):
        tools = [tools]
    return _names(str(t) for t in tools) if isinstance(tools, list) else set()


def enabled_advanced_tools(repo_path: str | Path | None = None, env: Mapping[str, str] | None = None) -> list[str]:
    """The advanced tools to serve, in registration order."""
    raw = (env if env is not None else os.environ).get(ENV_VAR, "")
    asked = _names(raw.split(",")) | config_tools(repo_path)
    if GROUP in asked or "all" in asked:
        return list(ADVANCED_TOOLS)
    return [t for t in ADVANCED_TOOLS if t in asked]


def register_advanced_tools(
    mcp: object,
    adapter: "KuzuAdapter",
    repo_path: str | None = None,
    staleness_header: str = "",
    enabled: Iterable[str] | None = None,
) -> list[str]:
    """Register the enabled advanced tools on ``mcp``; returns their names. Nothing is loaded until a tool runs."""
    names = list(enabled) if enabled is not None else enabled_advanced_tools(repo_path)
    registered: list[str] = []

    if "trace" in names:
        from code_intel.advanced.trace import DEFAULT_MAX_HOPS, DEFAULT_MAX_PATHS, format_trace, trace as run_trace

        async def trace(
            source: str,
            target: str,
            max_hops: int = DEFAULT_MAX_HOPS,
            max_paths: int = DEFAULT_MAX_PATHS,
            edges: list[str] | None = None,
            token_budget: int = DEFAULT_TOKEN_BUDGET,
        ) -> str:
            """How does A reach B? The call paths from one symbol to another, shortest first.

            Each hop gives the symbol, its file:line, and the line of the call that leads to it. With no path, says
            whether B reaches A instead.

            Args:
                source: Where the path starts: a name ("checkout"), "Class.method", "path/file.py:name", a file
                    path or a node id.
                target: Where it ends, in the same forms.
                max_hops: Longest path searched (default 6).
                max_paths: Most paths listed (default 5); paths up to 2 hops longer than the shortest are included.
                edges: Edge types to follow (default ["CALLS"]); add "IMPORTS", "EXTENDS", "USES_TYPE", ... to see
                    how A depends on B.
                token_budget: Answer size cap in tokens (default 1500); whole paths are cut, never half.

            Related: impact (everything that depends on B) | context (one symbol's callers and callees)
            """
            result = run_trace(adapter, source, target, max_hops=max_hops, max_paths=max_paths, edge_types=edges)
            return staleness_header + format_trace(result, token_budget=token_budget)

        mcp.add_tool(trace, name="trace")  # type: ignore[attr-defined]
        registered.append("trace")

    if registered:
        logger.info("Advanced tools served: %s", ", ".join(registered))
    return registered
