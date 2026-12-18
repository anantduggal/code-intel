"""Is each draw of a code-intel arm valid: did the model get code-intel's answers? Model-free.

The rule (2026-12-17): the model always uses code-intel's answers. A draw is VALID when code-intel's context was
injected into its prompt, or when the model made at least one code-intel call. A draw with neither is INVALID: retry
it, never score it. A unit review run without graph context is the ablation arm, valid by design. A code-intel
server that never came up is reported apart, as a harness error: not the model's doing.

Sources, any of them (a draw is the union of what they say about it):
- ``--review``: the review's JSON. Injection: ``stats.code_intel_context.injected`` (with ``chars`` > 0); a report
  older than that key falls back to ``stats.model_prompt.facts`` > 0. ``stats.unit_review.graph``: true injects
  into every unit prompt, false is the ablation. Per draw, ``stats.graph_tool_calls`` (``{tool: count}``, draw order)
  and ``stats.graph_tools_started`` (false: the relay never came up).
- ``--events``: a ``CODE_INTEL_CODEX_EVENTS`` folder, one ``<draw:03d>-<attempt>.jsonl`` per Codex call (attempts of
  one draw are added up). Code-intel calls are ``mcp_tool_call`` items of a code-intel server, and
  ``command_execution`` items that run the code-intel CLI.
- ``--stream``: a Claude Code stream-json transcript, one draw. Code-intel calls are ``tool_use`` of a code-intel MCP
  tool (``mcp__<server>__<tool>``) and Bash commands that run the CLI; the init event says whether the server
  connected.

A server counts as code-intel's when its name is ``code_intel``, ``codeintel`` or ``code-intel`` (``--server`` adds
another). Draws are numbered from 1, as the review numbers them.

    python -m eval.review.draw_valid [--review R.json] [--events DIR] [--stream S.jsonl]

It prints one JSON object (``valid``, ``retry``: the invalid draws, and per draw why) and exits 0 when every draw is
valid, 3 when one is not.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SERVERS = ("code_intel", "codeintel", "code-intel")
# The CLI as the PROGRAM of a command: at its start, after a shell separator, or after a wrapper (``bash -lc``,
# ``uv run``, ``env``), with or without a path; or ``python -m code_intel``. Not as an argument (``rg code-intel``).
_CLI = re.compile(
    r"(?:^|[;&|(`]|\b(?:ba|z)?sh\s+-l?c\s+['\"]?|\b(?:uv\s+run|uvx|env|exec|time|nice)\s+)\s*(?:\S*/)?"
    r"(?:code-intel(?=\s|$|['\"])|python3?(?:\s+-\w+)*\s+-m\s+code_intel\b)"
)
_EVENT_FILE = re.compile(r"^(\d+)-(\d+)$")


@dataclass
class Draw:
    """What the sources say about one draw: code-intel calls through MCP and through the CLI, and whether its server
    failed to come up."""

    mcp: int = 0
    cli: int = 0
    harness_error: list[str] = field(default_factory=list)


def injected(review: dict[str, Any] | None) -> tuple[bool | None, str]:
    """Whether code-intel's context went into the prompt, and the key that says so; ``(None, "")`` when the review
    does not say (or there is no review)."""
    stats = (review or {}).get("stats") or {}
    ctx = stats.get("code_intel_context")
    if isinstance(ctx, dict):
        return ctx.get("injected") is True and int(ctx.get("chars") or 0) > 0, "code_intel_context"
    unit = stats.get("unit_review")
    if isinstance(unit, dict) and isinstance(unit.get("graph"), bool):
        return unit["graph"], "unit_review"
    prompt = stats.get("model_prompt")
    if isinstance(prompt, dict) and "facts" in prompt:
        return int(prompt.get("facts") or 0) > 0, "model_prompt"
    return None, ""


def is_ablation(review: dict[str, Any] | None) -> bool:
    """A unit review run without graph context: the measurement arm that is valid by design."""
    stats = (review or {}).get("stats") or {}
    return (stats.get("unit_review") or {}).get("graph") is False  # whatever code_intel_context says about it


def from_review(review: dict[str, Any], draws: dict[int, Draw]) -> None:
    """Add the review's own per-draw record of graph tool calls (``--graph-tools``) to *draws*."""
    stats = review.get("stats") or {}
    started = stats.get("graph_tools_started") or []
    for n, calls in enumerate(stats.get("graph_tool_calls") or [], 1):
        d = draws.setdefault(n, Draw())
        d.mcp += sum(int(v) for v in (calls or {}).values())
        if n <= len(started) and started[n - 1] is False:
            d.harness_error.append("the code-intel relay never came up")


def _dicts(node: Any) -> Iterator[dict[str, Any]]:
    if isinstance(node, dict):
        yield node
        for v in node.values():
            yield from _dicts(v)
    elif isinstance(node, list):
        for v in node:
            yield from _dicts(v)


def _decoded(lines: Iterable[str]) -> Iterator[Any]:
    for line in lines:
        try:
            yield json.loads(line)
        except ValueError:
            continue


def ours(server: str, servers: Sequence[str]) -> bool:
    return server.lower() in servers


def count_codex(lines: Iterable[str], d: Draw, servers: Sequence[str]) -> None:
    """Add one Codex call's code-intel calls to *d*: MCP calls of a code-intel server (or of an unnamed one: the
    review's codex runs have no other), and commands that run the CLI."""
    for item in (i for event in _decoded(lines) for i in _dicts(event)):
        kind = item.get("type")
        if kind == "mcp_tool_call" and ours(str(item.get("server") or servers[0]), servers):
            d.mcp += 1
        elif kind == "command_execution":
            cmd = item.get("command")
            d.cli += bool(_CLI.search(" ".join(cmd) if isinstance(cmd, list) else str(cmd or "")))


def from_events(folder: Path, draws: dict[int, Draw], servers: Sequence[str]) -> None:
    """Add each ``<draw>-<attempt>.jsonl`` file of a ``CODE_INTEL_CODEX_EVENTS`` folder to its draw."""
    for f in sorted(folder.glob("*.jsonl")):
        m = _EVENT_FILE.match(f.stem)
        if m:
            count_codex(f.read_text().splitlines(), draws.setdefault(int(m[1]), Draw()), servers)


def _tool(name: str, servers: Sequence[str]) -> bool:
    parts = name.split("__")
    return len(parts) >= 3 and parts[0] == "mcp" and ours(parts[1], servers)


def count_claude(lines: Iterable[str], d: Draw, servers: Sequence[str]) -> None:
    """Add a Claude Code stream-json run's code-intel calls to *d*, and a code-intel server that did not connect."""
    for event in _decoded(lines):
        for s in (event.get("mcp_servers") or []) if event.get("subtype") == "init" else []:
            if ours(str(s.get("name")), servers) and s.get("status") != "connected":
                d.harness_error.append(f"the code-intel MCP server is {s.get('status')}")
        for use in (i for i in _dicts(event) if i.get("type") == "tool_use"):
            name, command = str(use.get("name") or ""), str((use.get("input") or {}).get("command") or "")
            d.mcp += _tool(name, servers)
            d.cli += name == "Bash" and bool(_CLI.search(command))


def draw_numbers(review: dict[str, Any] | None, draws: dict[int, Draw]) -> list[int]:
    """The draws to judge: those a source said something about, and every draw the review ran
    (``stats.model_prompt.draws``), so a draw nothing was recorded for is judged too."""
    ran = int(((((review or {}).get("stats") or {}).get("model_prompt")) or {}).get("draws") or 0)
    return sorted(set(draws) | set(range(1, ran + 1))) or [1]


def _why(d: Draw, ablation: bool, injected_by: str) -> str:
    if ablation:
        return "the ablation arm (unit review without graph context)"
    if injected_by:
        return f"code-intel context injected ({injected_by})"
    if d.mcp + d.cli:
        return f"{d.mcp + d.cli} code-intel call(s)"
    return "no code-intel context injected and no code-intel call"


def verdicts(review: dict[str, Any] | None, draws: dict[int, Draw]) -> dict[str, Any]:
    """Each draw's verdict, and the draws to retry."""
    done, how = injected(review)
    ablation = is_ablation(review)
    rows = []
    for n in draw_numbers(review, draws):
        d = draws.get(n, Draw())
        valid = ablation or done is True or d.mcp + d.cli > 0
        why = _why(d, ablation, how if done else "")
        rows.append({"draw": n, "valid": valid, "why": why, "mcp": d.mcp, "cli": d.cli, "harness_error": d.harness_error})
    retry = [r["draw"] for r in rows if not r["valid"]]
    return {"valid": not retry, "retry": retry, "injected": done, "injected_from": how or None, "draws": rows}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.review.draw_valid", description="Is each draw valid: did the model get code-intel's answers?"
    )
    parser.add_argument("--review", help="the review's JSON")
    parser.add_argument("--events", help="a CODE_INTEL_CODEX_EVENTS folder (Codex calls)")
    parser.add_argument("--stream", help="a Claude Code stream-json transcript (one draw)")
    parser.add_argument("--server", action="append", default=[], help="another name of the code-intel MCP server")
    args = parser.parse_args(argv)
    if not (args.review or args.events or args.stream):
        parser.error("give at least one of --review, --events, --stream")
    servers = (*SERVERS, *(s.lower() for s in args.server))
    review = json.loads(Path(args.review).read_text()) if args.review else None
    draws: dict[int, Draw] = {}
    if review is not None:
        from_review(review, draws)
    if args.events:
        from_events(Path(args.events), draws, servers)
    if args.stream:
        count_claude(Path(args.stream).read_text().splitlines(), draws.setdefault(1, Draw()), servers)
    out = verdicts(review, draws)
    print(json.dumps(out))
    return 0 if out["valid"] else 3


if __name__ == "__main__":
    sys.exit(main())
