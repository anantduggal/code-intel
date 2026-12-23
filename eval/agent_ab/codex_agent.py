"""Codex CLI as an agent of the A/B harness: how a run is put to ``codex exec`` and read back.

Why: the localization head-to-head (BEAT_SOTA A8, bar R6) compares code-intel's arms against Codex as shipped, so a
Codex run must be as clean as a Claude Code run, and scored into the same row fields.
- ``--ignore-user-config``: the user's config.toml can list MCP servers (code-intel among them), so it is not read.
  The login still comes from CODEX_HOME. The code-intel server reaches a "with code-intel" run only through the
  entry `code-intel setup --agents codex` wrote into the work dir, passed as ``-c mcp_servers.<name>.*`` overrides.
  Codex would read that file itself only for a project trusted in the user's config, and trusting every temporary
  work dir would write them all there.
- ``-s read-only``: commands may read anything but write nothing; no network, so no fetching of the upstream fix.
- ``web_search="disabled"``: the agent's own web search would find the issue's fix upstream.
- ``--ephemeral``: no session files; ``--json``: one event per line; ``-o``: the final message, verbatim.

The JSONL schema (codex-cli 0.178): ``thread.started``, ``turn.started``, ``item.started|updated|completed`` with an
item of type ``agent_message``, ``reasoning``, ``command_execution``, ``mcp_tool_call``, ``web_search``,
``file_change`` or ``todo_list``, then ``turn.completed`` with ``usage`` (``input_tokens`` including
``cached_input_tokens``, ``output_tokens`` including ``reasoning_output_tokens``), or ``turn.failed`` / ``error``.
"""

from __future__ import annotations

import json
import tomllib
from collections import Counter
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from code_intel.review.price import Price

SERVER_NAME = "codeintel"  # code-intel setup's server name, as for Claude Code
# Codex names a tool call by its item type; MCP calls are renamed mcp__<server>__<tool> so the row reads like Claude's
ITEM_TOOL = {"command_execution": "shell", "web_search": "web_search", "file_change": "file_change"}
STARTUP_FAILURE = ("failed to start", "MCP client for", "mcp startup")
# `codex exec` cancels every MCP call that needs interactive approval ("interactive approval is unavailable in exec
# mode"), which by default is every call: R6-SANITY 14:01 ran 3 DS runs whose 11 code-intel calls were all cancelled.
# Approving the server's tools is Codex's counterpart of the `--allowedTools mcp__codeintel__*` Claude Code gets.
APPROVE_TOOLS = ("default_tools_approval_mode", "approve")


def codex_argv(
    codex_bin: str,
    model: str,
    prompt: str,
    work: Path,
    last_message: Path,
    servers: list[str],
    effort: str = "",
    sandbox: str = "read-only",
    own_rules: bool = False,
) -> list[str]:
    """The command line of one run. `servers` are the ``-c`` overrides of server_overrides (empty: no code-intel);
    `sandbox` is read-only, or workspace-write for R7, where the agent fixes the issue (writes inside the work dir
    only, no network). No memories and no project docs (under a workspace folder with a git marker, Codex read
    that folder's AGENTS.md); `own_rules` keeps only the work dir's own AGENTS.md, for an arm whose treatment it is."""
    argv = [
        codex_bin,
        "exec",
        "--json",
        "--ephemeral",
        "--disable",
        "memories",
        "-c",
        "project_root_markers=[]" if own_rules else "project_doc_max_bytes=0",
        "--ignore-user-config",
        "--skip-git-repo-check",
        "-s",
        sandbox,
        "-C",
        str(work),
        "-m",
        model,
        "-o",
        str(last_message),
        "-c",
        'web_search="disabled"',
        *servers,
    ]
    if effort:
        argv += ["-c", f"model_reasoning_effort={json.dumps(effort)}"]
    return [*argv, prompt]


def server_overrides(project_config: Path) -> list[str]:
    """``-c`` overrides that declare every MCP server of a project's .codex/config.toml (as `code-intel setup`
    wrote it), so an untrusted work dir gets exactly that server, its tools approved (APPROVE_TOOLS) unless the
    config says otherwise. JSON strings and arrays are valid TOML values."""
    if not project_config.exists():
        return []
    servers = tomllib.loads(project_config.read_text()).get("mcp_servers") or {}
    return [
        arg
        for name, entry in servers.items()
        for key, value in {APPROVE_TOOLS[0]: APPROVE_TOOLS[1], **entry}.items()
        for arg in ("-c", f"mcp_servers.{name}.{key}={_toml_value(value)}")
    ]


def _toml_value(value: Any) -> str:
    if isinstance(value, dict):  # an inline table, e.g. env = {PYTHONUNBUFFERED = "1"}
        return "{" + ", ".join(f"{k} = {_toml_value(v)}" for k, v in value.items()) + "}"
    return json.dumps(value)


def parse_codex(stdout: str, stderr: str, last_message: str | None, price: Price | None) -> dict[str, Any]:
    """The row fields of a Codex run, under the names parse_stream gives a Claude Code run.

    Codex reports usage per turn, not per model request: `first_turn_in` and `per_request_in` stay empty, and
    `num_turns` counts tool calls + 1 (each call follows one model request, and one more writes the answer)."""
    events = [e for e in map(_json, stdout.splitlines()) if e]
    kinds = Counter(e.get("type") for e in events)
    items = [e["item"] for e in events if e.get("type") == "item.completed" and isinstance(e.get("item"), dict)]
    usage = _usage(events)
    failed = kinds["turn.failed"] + kinds["error"] > 0
    return {
        "final_text": _final_text(items, last_message),
        "result_subtype": "error" if failed else "success",
        "is_error": failed or not kinds["turn.completed"],
        "duration_ms": None,
        "duration_api_ms": None,
        "cost_usd": cost_usd(usage, price),
        "tokens": _tokens(usage),
        "first_turn_in": None,
        "n_requests": None,
        "per_request_in": [],
        **_tool_fields(items, stderr),
        "ci_tools_listed": [],
        "model_reported": None,
        "has_init": bool(kinds["thread.started"]),
        "has_result_event": bool(kinds["turn.completed"]),
        "codex_errors": _errors(events),
    }


def _final_text(items: list[dict], last_message: str | None) -> str:
    """The -o file holds the final message verbatim; the last agent message is the fallback."""
    if last_message is not None:
        return last_message
    messages = [it.get("text") or "" for it in items if it.get("type") == "agent_message"]
    return messages[-1] if messages else ""


def _tool_fields(items: list[dict], stderr: str) -> dict[str, Any]:
    """Tool calls by name, and the code-intel calls among them, as parse_stream counts them."""
    calls = [name for name in map(_tool_name, items) if name]
    ci = [it for it in items if it.get("type") == "mcp_tool_call" and it.get("server") == SERVER_NAME]
    return {
        "num_turns": len(calls) + 1,
        "tool_calls": dict(Counter(calls)),
        "n_tool_calls": len(calls),
        "n_ci_calls": len(ci),
        "ci_sequence": [it.get("tool") or "?" for it in ci],
        "used_ci": bool(ci),
        "tool_errors": sum(it.get("status") == "failed" for it in items),
        **_ci_errors(ci),
        "mcp_status": {SERVER_NAME: _server_status(ci, stderr)},
        "mcp_lazy": True,  # Codex starts a stdio server at its first call: no call, no status
    }


def _errors(events: list[dict]) -> list[str]:
    """The message of each failed turn or error event (a top-level `message`, or the `error` object's)."""
    failures = [e for e in events if e.get("type") in ("turn.failed", "error")]
    return [str(e.get("message") or (e.get("error") or {}).get("message"))[:300] for e in failures]


def _json(line: str) -> dict | None:
    try:
        ev = json.loads(line)
    except json.JSONDecodeError:
        return None
    return ev if isinstance(ev, dict) else None


def _tool_name(item: dict) -> str:
    if item.get("type") == "mcp_tool_call":
        return f"mcp__{item.get('server')}__{item.get('tool')}"
    return ITEM_TOOL.get(item.get("type") or "", "")


def _usage(events: list[dict]) -> Counter[str]:
    """Usage summed over the run's turns (one turn per `codex exec`; summed in case a run has more)."""
    total: Counter[str] = Counter()
    for e in events:
        if e.get("type") == "turn.completed":
            total.update({k: int(v) for k, v in (e.get("usage") or {}).items() if isinstance(v, (int, float))})
    return total


def _tokens(usage: Counter[str]) -> dict[str, int]:
    """Claude's split: cached input is `cache_read`, the rest of the input is `input`; Codex has no cache writes."""
    cached, total_in, out = usage["cached_input_tokens"], usage["input_tokens"], usage["output_tokens"]
    return {
        "input": total_in - cached,
        "cache_creation": 0,
        "cache_read": cached,
        "output": out,
        "total_in": total_in,
        "total": total_in + out,
    }


def cost_from_tokens(tokens: dict, price: Price | None) -> float | None:
    """cost_usd from a row's ``tokens`` (the inverse of _tokens): prices a run recorded before its model had one."""
    usage = Counter(input_tokens=tokens["total_in"], cached_input_tokens=tokens["cache_read"], output_tokens=tokens["output"])
    return cost_usd(usage, price)


def cost_usd(usage: Counter[str], price: Price | None) -> float | None:
    """Tokens × the model's list price (per million tokens), or None when no price is pinned for the model."""
    if not price:
        return None
    cached = usage["cached_input_tokens"]
    dollars = (
        (usage["input_tokens"] - cached) * price["input"] + cached * price["cached_input"] + usage["output_tokens"] * price["output"]
    ) / 1e6
    return round(dollars, 6)


def _ci_errors(ci: list[dict]) -> dict[str, Any]:
    """A code-intel call that got no answer (cancelled, transport, server crash) vs an answer that is itself an error,
    such as "No symbol named X" for a name the agent guessed (R6-SANITY-CODEX 14:3x failed a run on the second kind)."""
    failed = [it for it in ci if it.get("error")]
    return {
        "ci_errors": len(failed),
        "ci_error_answers": sum(it.get("status") == "failed" and not it.get("error") for it in ci),
        "mcp_error": str((failed[0].get("error") or {}).get("message", "")) if failed else "",
    }


def _server_status(ci_items: list[dict], stderr: str) -> str:
    """'connected' once a code-intel call came back, 'failed' when the server could not start, else 'unknown'
    (Codex starts stdio servers lazily, at the first call: a run that never calls the server cannot tell)."""
    if any(it.get("status") == "completed" for it in ci_items):
        return "connected"
    failed_start = SERVER_NAME in stderr and any(s in stderr for s in STARTUP_FAILURE)
    return "failed" if failed_start or ci_items else "unknown"
