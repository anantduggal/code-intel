"""Which MCP tools the server exposes.

Every tool definition is sent to the model on every request, used or not. Measured in an agent A/B run, the full
set of a dozen tools cost about 10k input tokens per run and none was picked up. So the default surface is the five
tools that answer the questions agents actually ask, and the rest is opt-in:

    CODE_INTEL_TOOLS=core                      # default: search, callers, impact, context, cypher
    CODE_INTEL_TOOLS=core,dead_code,coupling   # core plus named extras
    CODE_INTEL_TOOLS=all                       # everything this install can serve
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterable, Mapping
from typing import Any

from code_intel.advanced import ADVANCED_TOOLS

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
    "review_skills",  # review skills on demand: names, then one skill's checks, then one view
    "review_skill",
    "review_view",
    *ADVANCED_TOOLS,  # trace, ...: code_intel/advanced (group name "advanced")
)

#: Served whenever the server is given a change's review context (code_intel.mcp.flagged), whatever
#: CODE_INTEL_TOOLS says: a model reviewing that change always has code-intel's flags.
REVIEW_TOOL = "review_context"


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
        elif name == "advanced":
            out.update(ADVANCED_TOOLS)
        elif name in CORE_TOOLS or name in OPTIONAL_TOOLS:
            out.add(name)
        else:
            logger.warning("%s: unknown tool %r ignored (known: %s)", ENV_VAR, name, ", ".join(CORE_TOOLS + OPTIONAL_TOOLS))
    return frozenset(out)


#: Keys whose value maps names to schemas (a parameter may be called "title"; that one stays).
_NAME_MAPS = ("properties", "$defs", "definitions")


def compact_schema(schema: Any) -> Any:
    """``schema`` without what pydantic adds for humans: titles, null defaults, and ``anyOf [X, null]`` for an
    optional X (it is already optional by not being required). Arguments are still validated by the tool's
    pydantic model, so a client may send null or omit a value as before."""
    if isinstance(schema, list):
        return [compact_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key == "title":
            continue
        if key in _NAME_MAPS and isinstance(value, dict):
            out[key] = {name: compact_schema(sub) for name, sub in value.items()}
        else:
            out[key] = compact_schema(value)
    any_of = out.get("anyOf")
    if isinstance(any_of, list) and len(any_of) == 2 and {"type": "null"} in any_of:
        out.pop("anyOf")
        out.update(next(s for s in any_of if s != {"type": "null"}))
        if "default" in out and out["default"] is None:
            out.pop("default")
    return out


def compact_tools(mcp: object) -> int:
    """Compact every registered tool's input schema in place; returns the bytes saved."""
    saved = 0
    for tool in mcp._tool_manager.list_tools():  # type: ignore[attr-defined]
        before = len(json.dumps(tool.parameters, separators=(",", ":")))
        tool.parameters = compact_schema(tool.parameters)
        saved += before - len(json.dumps(tool.parameters, separators=(",", ":")))
    return saved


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
    """Short server instructions: when to reach for these tools. The tool descriptions say what each one does."""
    on = set(enabled)
    extra = sorted(on - set(CORE_TOOLS) - {REVIEW_TOOL})
    text = "Code graph of this repo: definitions, callers, change impact. Faster than grep."
    if REVIEW_TOOL in on:
        text += f" {REVIEW_TOOL}: every flag code-intel's checks raise on the change under review, with its code."
    if extra:
        text += " Also: " + ", ".join(extra) + "."
        text += " Their scope argument takes 'fe' (frontend), 'be' (backend), 'cross' (shared flags) or null (all)."
    return text
