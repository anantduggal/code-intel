"""Which MCP tools the server exposes.

Every tool definition is sent to the model on every request, used or not. Measured in an agent A/B run, the full
set of a dozen tools cost about 10k input tokens per run and none was picked up. So the default surface is the six
tools that answer the questions agents actually ask, and the rest is opt-in:

    CODE_INTEL_TOOLS=core                      # default: search, explain, callers, impact, context, sql
    CODE_INTEL_TOOLS=core,dead_code,coupling   # core plus named extras
    CODE_INTEL_TOOLS=all                       # everything this install can serve
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from code_intel.advanced import ADVANCED_TOOLS
from code_intel.agent.rules import HOLDS, rules

if TYPE_CHECKING:
    from mcp.types import Implementation

logger = logging.getLogger(__name__)

ENV_VAR = "CODE_INTEL_TOOLS"

#: The default surface, in the order the instructions mention them.
CORE_TOOLS: tuple[str, ...] = ("search", "explain", "callers", "impact", "context", "sql")

#: Served only when named in CODE_INTEL_TOOLS (or with "all").
OPTIONAL_TOOLS: tuple[str, ...] = (
    "query",  # the earlier name and signature of search
    "detect_changes",
    "diff_impact",
    "dead_code",
    "coupling",
    "list_features",
    "feature_context",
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


#: Every tool name CODE_INTEL_TOOLS may list one by one.
_KNOWN_TOOLS: tuple[str, ...] = CORE_TOOLS + OPTIONAL_TOOLS

#: Tools that have another name now. A setting that names the old one means the new one.
_RENAMED = {"cypher": "sql"}

#: Names that stand for a set of tools.
_GROUPS: dict[str, tuple[str, ...]] = {"core": CORE_TOOLS, "all": _KNOWN_TOOLS, "advanced": ADVANCED_TOOLS}


def enabled_tools(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """The tool names to serve, from ``CODE_INTEL_TOOLS``: comma-separated tool names and the groups ``core``,
    ``all`` and ``advanced``. Unset or empty means ``core``; an unknown name is logged and ignored."""
    raw = (env if env is not None else os.environ).get(ENV_VAR, "").strip()
    names = {_RENAMED.get(n.strip(), n.strip()) for n in raw.split(",") if n.strip()} or {"core"}
    out: set[str] = set()
    for name in names:
        if name in _GROUPS:
            out.update(_GROUPS[name])
        elif name in _KNOWN_TOOLS:
            out.add(name)
        else:
            logger.warning("%s: unknown tool %r ignored (known: %s)", ENV_VAR, name, ", ".join(_KNOWN_TOOLS))
    return frozenset(out)


#: Keys whose value maps names to schemas (a parameter may be called "title"; that one stays).
_NAME_MAPS = ("properties", "$defs", "definitions")

#: The null branch of pydantic's ``anyOf [X, null]`` for an optional X (either position).
_NULL = {"type": "null"}


def compact_schema(schema: Any) -> Any:
    """``schema`` without what pydantic adds for humans: titles, null defaults, and ``anyOf [X, null]`` for an
    optional X (it is already optional by not being required). Arguments are still validated by the tool's
    pydantic model, so a client may send null or omit a value as before."""
    if isinstance(schema, list):
        return [compact_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    # Under a name map (a dict under "properties", ...) the names stay, "title" too; each schema in it is compacted.
    out = {
        key: {name: compact_schema(sub) for name, sub in value.items()}
        if key in _NAME_MAPS and isinstance(value, dict)
        else compact_schema(value)
        for key, value in schema.items()
        if key != "title"
    }
    return _without_null_branch(out)


def _without_null_branch(out: dict[str, Any]) -> dict[str, Any]:
    """Fold pydantic's optional: when ``out["anyOf"]`` is a list of two entries, one of them ``{"type": "null"}``,
    ``out`` loses its ``anyOf``, takes the other entry's keys (they win over its own) and drops a null default; it is
    changed in place and returned. The other entry must be a schema (a dict), as pydantic writes it. Any other ``out``
    is returned untouched."""
    any_of = out.get("anyOf")
    if not (isinstance(any_of, list) and len(any_of) == 2 and _NULL in any_of):
        return out
    out.pop("anyOf")
    out.update(next(s for s in any_of if s != _NULL))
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


#: Of the tools of a server Claude Code shows the model the names alone, until it searches for one: what they are for is read by nobody when
#: the first step is chosen. A tool with this mark is there from the start with its description, unless who set the server up says otherwise
#: (https://code.claude.com/docs/en/mcp, "Mark a tool to load upfront or stay deferred"). Other clients do not read it.
SEEN_AT_ONCE = {"anthropic/alwaysLoad": True}
#: Those that answer a first question. ``sql`` is for what they leave open, and the optional ones were asked for by name.
FIRST_TOOLS = tuple(name for name in CORE_TOOLS if name != "sql")


#: Characters that an answer with code may have. Of a tool that does not say so Claude Code puts one over 50,000 into a file and gives the
#: model the name of that ("MCP output limits and warnings", the same page).
LONG_ANSWERS = {"explain": 130_000, "context": 70_000}

#: Codex passes on 10,000 tokens of an answer, four bytes each, its beginning and its end. From this version on its config file can say more
#: for one tool (``output_token_limit``). ``code-intel setup`` writes that, and this variable beside it, so that the server knows.
CODEX, CODEX_KNOWS_LIMITS = "codex-mcp-client", (0, 152)
ENV_LONG_ANSWERS = "CODE_INTEL_LONG_ANSWERS"
SHORT_ANSWER = 37_000  # bytes, with room for what stands around it


def in_json(text: str) -> int:
    """The bytes of a text as Codex counts them: those of the JSON around it, where a line break and a quote have two."""
    return len(json.dumps(text, ensure_ascii=False).encode(errors="replace")) - 2


def why_short(client: Implementation | None, env: Mapping[str, str] = os.environ) -> str:
    """Why a long answer would reach this client with its middle cut out, and what helps; "" where it arrives whole."""
    if client is None or client.name != CODEX:
        return ""
    numbers = re.match(r"(\d+)\.(\d+)", client.version)
    if numbers is None or tuple(map(int, numbers.groups())) < CODEX_KNOWS_LIMITS:
        return (
            "This version of Codex passes on about 10,000 tokens of an answer. Update Codex and run `code-intel setup` to get more in one."
        )
    return (
        ""
        if env.get(ENV_LONG_ANSWERS)
        else "Codex passes on about 10,000 tokens of an answer. Run `code-intel setup` once more to get more in one."
    )


def mark_tools(mcp: object) -> None:
    """Mark the tools that answer a first question, so that they are seen from the start, and those with long answers. The first of them says
    that these words hold over older ones: its description is all that a subagent of Claude Code gets of the server."""
    tools = {tool.name: tool for tool in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
    first = next((name for name in (*FIRST_TOOLS, *tools) if name in tools), None)
    if first is not None:
        tools[first].description = f"{tools[first].description} {HOLDS}"
    for tool in tools.values():
        seen = SEEN_AT_ONCE if tool.name in FIRST_TOOLS else {}
        long = {"anthropic/maxResultSizeChars": LONG_ANSWERS[tool.name]} if tool.name in LONG_ANSWERS else {}
        if seen or long:
            tool.meta = {**(tool.meta or {}), **seen, **long}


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
    """The server's instructions. Claude Code hands on the first 4,096 characters of them, and Codex advises that the first 512 be enough
    by themselves, so they begin with what the server is for."""
    on = set(enabled)
    extra = sorted(on - set(CORE_TOOLS) - {REVIEW_TOOL})
    text = f"Code graph of this repo. Use before grep: how X works, who uses X, what breaks. {HOLDS}\n"
    if REVIEW_TOOL in on:
        text += f"{REVIEW_TOOL}: every flag code-intel's checks raise on the change under review, with its code.\n"
    text += rules(on)
    if extra:
        text += "Also: " + ", ".join(extra) + ". Their scope argument takes 'fe' (frontend), 'be' (backend) or null (all)."
    return text.rstrip("\n")
