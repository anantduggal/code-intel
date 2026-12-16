"""Which MCP tools the server exposes.

Every tool definition is sent to the model on every request, used or not. Measured in an agent A/B run, the full
set of a dozen tools cost about 10k input tokens per run and none was picked up. So the default surface is the five
tools that answer the questions agents actually ask, and the rest is opt-in:

    CODE_INTEL_TOOLS=core                      # default: search, callers, impact, context, cypher
    CODE_INTEL_TOOLS=core,dead_code,coupling   # core plus named extras
    CODE_INTEL_TOOLS=all                       # everything this install can serve
"""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable, Mapping

logger = logging.getLogger(__name__)

ENV_VAR = "CODE_INTEL_TOOLS"

#: The default surface, in the order the instructions mention them.
CORE_TOOLS: tuple[str, ...] = ("search", "callers", "impact", "context", "cypher")

#: Served only when named in CODE_INTEL_TOOLS (or with "all").
OPTIONAL_TOOLS: tuple[str, ...] = (
    "query",  # the earlier name and signature of search
    "detect_changes",
    "diff_impact",
    "dead_code",
    "coupling",
    "list_features",
    "feature_context",
    "feature_flag",
    "api_surface",
    "query_intent",
    "link_doc",
    "query_feature",
)


def enabled_tools(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """The tool names to serve, from ``CODE_INTEL_TOOLS`` (comma-separated names, ``core`` and ``all``)."""
    raw = (env if env is not None else os.environ).get(ENV_VAR, "").strip()
    names = {n.strip() for n in raw.split(",") if n.strip()} or {"core"}
    out: set[str] = set()
    for name in names:
        if name == "core":
            out.update(CORE_TOOLS)
        elif name == "all":
            out.update(CORE_TOOLS + OPTIONAL_TOOLS)
        elif name in CORE_TOOLS or name in OPTIONAL_TOOLS:
            out.add(name)
        else:
            logger.warning("%s: unknown tool %r ignored (known: %s)", ENV_VAR, name, ", ".join(CORE_TOOLS + OPTIONAL_TOOLS))
    return frozenset(out)


def prune_tools(mcp: object, enabled: Iterable[str]) -> list[str]:
    """Remove every registered tool not in ``enabled``; returns the removed names."""
    keep = set(enabled)
    registered = [t.name for t in mcp._tool_manager.list_tools()]  # type: ignore[attr-defined]
    removed = [name for name in registered if name not in keep]
    for name in removed:
        mcp.remove_tool(name)  # type: ignore[attr-defined]
    if removed:
        logger.info("Tools not served (set %s to add them): %s", ENV_VAR, ", ".join(sorted(removed)))
    return removed


def instructions(enabled: Iterable[str]) -> str:
    """Short server instructions naming only the tools that are served."""
    on = set(enabled)
    lines = {
        "search": "search: where is X defined or handled (a name, an error message, or a description)",
        "callers": "callers: who calls X",
        "impact": "impact: what breaks if I change X",
        "context": "context: everything about one symbol",
        "cypher": "cypher: any other question about the code graph",
    }
    parts = [lines[n] for n in CORE_TOOLS if n in on]
    extra = sorted(on - set(CORE_TOOLS))
    text = "Code graph of this repository. " + "; ".join(parts) + "."
    if extra:
        text += " Also: " + ", ".join(extra) + "."
        text += " Their scope argument takes 'fe' (frontend), 'be' (backend), 'cross' (shared flags) or null (all)."
    return text
