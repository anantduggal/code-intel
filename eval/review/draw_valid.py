"""Is each draw of a code-intel arm valid: did the model get code-intel's answers? Model-free.

The rule (2026-12-17): the model always uses code-intel's answers. A draw is VALID when code-intel's context was
injected into its prompt, or when the model made at least one code-intel call. A draw with neither is INVALID: retry
it, never score it. A unit review run without graph context is the ablation arm, valid by design. A code-intel
server that never came up is reported apart, as a harness error: not the model's doing.

Sources, any of them (a draw is the union of what they say about it):
- ``--review``: the review's JSON. Injection: ``stats.code_intel_context.injected`` (with ``chars`` > 0). A model
  review older than that key injected code-intel's graph context unless it was the plain control (its ``model``
  says ``plain: no code-intel``); its fact count can be 0 for a change with no callers, so it is not the test.
  ``stats.unit_review.graph``: true injects
  into every unit prompt, false is the ablation. Per draw, ``stats.graph_tool_calls`` (``{tool: count}``, draw order)
  and ``stats.graph_tools_started`` (false: the relay never came up).
- ``--events``: a ``CODE_INTEL_CODEX_EVENTS`` folder, one ``<n:03d>-<k>.jsonl`` per Codex call, by the number the
  review gave that call (files of one number are added up; the review numbers every Codex call from one counter, so
  ``k`` is 1). Code-intel calls are ``mcp_tool_call`` items of a code-intel server, and ``command_execution`` items
  that run the code-intel CLI. With ``--review`` too, the review's record of its relay's calls and these events are
  two records of the same MCP calls, never added: a draw with events is judged by them (the relay logs a call once its
  reply is ready, which Codex may have given up on), and the relay's record stands in for a draw with none.
- ``--prompt`` with ``--context``: for a harness that injects code-intel's output itself (its review-context
  markdown), whether that output reached the prompt it sent, whole.
- ``--stream``: a Claude Code stream-json transcript, one draw. Code-intel calls are ``tool_use`` of a code-intel MCP
  tool (``mcp__<server>__<tool>``) and Bash commands that run the CLI; the init event says whether the server
  connected.

A code-intel call counts only when it brought back an answer: a call that failed (an error, a failed or declined
command, a command whose CLI runs only printed usage, or printed nothing, or whose output ends in the CLI's ``Error:
<message>``, which a pipe's exit code hides; ``command -v code-intel`` runs nothing) is counted
apart, in ``failed``, and listed in ``failed_by_tool`` with its error's first words (``cli:<subcommand>`` for the CLI).
A call whose answer never came (a Codex item that never completed, a Claude tool_use with an id and no tool_result:
the run was cut) is not counted at all. A git-reading tool that answers ``no_repository`` (the server's folder has no git repository, as an
exported tree) is also a harness error: the setup's, not the model's. A Codex item is read once, from its ``item.completed`` event. A server counts as
code-intel's when its name is ``code_intel``, ``codeintel`` or ``code-intel`` (``--server`` adds
another). Draws are numbered from 1, as the review numbers them.

    python -m eval.review.draw_valid [--review R.json] [--events DIR] [--stream S.jsonl]

It prints one JSON object (``valid``, ``retry``: the invalid draws, and per draw why). Exit 0: every draw is valid.
Exit 3: retry the draws in ``retry``. A draw can be invalid on every retry (a model with no reason to call code-intel
calls it no more the next time), so retries are capped: with ``--attempt N`` at ``--max-attempts`` (default 3, the
draw and two retries), an invalid draw is final instead (``final``, exit 4): count it as invalid, never drop it.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SERVERS = ("code_intel", "codeintel", "code-intel")
PLAIN = "plain: no code-intel"  # the plain control's mark in the answer's model name
# A git-reading tool's answer when the server's folder has no git repository (an exported tree): the harness's setup
NO_REPOSITORY = "no_repository"
SETUP_ERROR = "the code-intel server's folder has no git repository (no_repository): the harness's setup, not the model"
# A command runs the CLI when the PROGRAM of one of its segments is code-intel (any path) or ``python -m code_intel``.
# Segments: split on ``&&``, ``||``, ``;``, ``|``, ``$(`` and backticks. Before the program: env assignments
# (``X=1``) and wrappers (``bash -lc``, ``uv run``/``uvx``, ``env``, ``timeout 60``, ``nice -n 10``..., with their
# options). Never an argument (``rg code-intel``).
_SEGMENTS = re.compile(r"&&|\|\||[;|\n`]|\$\(")
_ASSIGN = re.compile(r"^\w+=")
_PYTHON = re.compile(r"^python(?:\d+(?:\.\d+)?)?$")
_SHELLS = {"sh", "bash", "zsh"}
_UV_VALUE_OPTIONS = {
    "--python",
    "-p",
    "--project",
    "--from",
    "--with",
    "--directory",
    "--package",
    "--extra",
    "--group",
    "--index",
    "--index-url",
    "--env-file",
    "--with-requirements",
}
#: A wrapper before the program: its options that take a value, and how many plain words it takes before the program
#: (``timeout 60``: the duration).
_WRAPPERS: dict[str, tuple[frozenset[str], int]] = {
    "env": (frozenset({"-u", "--unset", "-C", "--chdir"}), 0),
    "exec": (frozenset({"-a"}), 0),
    "time": (frozenset({"-f", "--format", "-o", "--output"}), 0),
    "nice": (frozenset({"-n", "--adjustment"}), 0),
    "timeout": (frozenset({"-s", "--signal", "-k", "--kill-after"}), 1),
    "command": (frozenset(), 0),
    "sudo": (frozenset({"-u", "--user", "-g", "--group"}), 0),
    "nohup": (frozenset(), 0),
    "uvx": (frozenset(_UV_VALUE_OPTIONS), 0),
}
#: Words that make a CLI run print its usage, never an answer (click's ``--help``; ``--version`` is no option of it)
_USAGE_ONLY = frozenset({"--help", "--version"})
#: A shell redirect: ``2>&1``, ``>/dev/null``, or an operator whose target is the next word (``> out.txt``)
_REDIRECT = re.compile(r"^\d*(?:>>?|<(?!\w+>$))(&\d+|&-)?(.*)$")  # not a ``<lambda>`` argument
#: Stdout sent to a file (not ``/dev/null``): a later command may read it, so an empty output there is no failure
_STDOUT_TO_FILE = re.compile(r"(?:^|[\s;])[1&]?>>?(?!&)\s*(?!/dev/null\b)[^\s;&|]")
_EVENT_FILE = re.compile(r"^(\d+)-(\d+)$")


def _skip_options(words: Sequence[str], i: int, values: frozenset[str] | set[str]) -> int:
    """The index past a wrapper's options from *i*, one of *values* with its value (``--from code-intel``)."""
    while i < len(words) and words[i].startswith("-"):
        i += 2 if words[i] in values else 1
    return i


def _program(words: Sequence[str]) -> int:
    """The index of a segment's program: past env assignments and wrappers."""
    i = 0
    while i < len(words):
        w, nxt = words[i].rsplit("/", 1)[-1], words[i + 1] if i + 1 < len(words) else ""
        if _ASSIGN.match(words[i]):
            i += 1
        elif w == "command" and nxt in ("-v", "-V"):
            return len(words)  # a lookup of the program: it runs nothing
        elif w in _SHELLS and nxt.startswith("-") and "c" in nxt:
            i += 2
        elif w == "uv" and nxt == "run":
            i = _skip_options(words, i + 2, _UV_VALUE_OPTIONS)
        elif w in _WRAPPERS:
            values, plain = _WRAPPERS[w]
            i = _skip_options(words, i + 1, values) + plain
        else:
            return i
    return i


def _cli_args(words: Sequence[str]) -> list[str] | None:
    """The words after the program when it is code-intel or ``python -m code_intel`` (the subcommand first);
    ``None`` when it is another program."""
    i = _program(words)
    name = words[i].rsplit("/", 1)[-1] if i < len(words) else ""
    if name == "code-intel":
        return list(words[i + 1 :])
    rest = list(words[i + 1 :])
    if not _PYTHON.match(name) or "-m" not in rest:
        return None
    k = rest.index("-m") + 1
    module = rest[k] if k < len(rest) else ""
    if module != "code_intel" and not module.startswith("code_intel."):
        return None
    return rest[k + 1 :]


def _unredirected(args: Sequence[str]) -> list[str]:
    """*args* without shell redirects (``2>&1``, ``>/dev/null``, ``> out.txt`` with its target)."""
    out: list[str] = []
    target = False
    for w in args:
        m = _REDIRECT.match(w)
        if target or m:
            target = bool(m) and not (m[1] or m[2])
            continue
        out.append(w)
    return out


def cli_runs(command: str) -> list[list[str]]:
    """Each run of the CLI in *command*'s segments: the words after its program, redirects left out."""
    runs = []
    for segment in _SEGMENTS.split(command):
        words = segment.replace("'", " ").replace('"', " ").replace("(", " ").replace(")", " ").split()
        args = _cli_args(words) if words else None
        if args is not None:
            runs.append(_unredirected(args))
    return runs


def asks(args: Sequence[str]) -> bool:
    """Whether a CLI run asks about the code: a subcommand, and no ``--help`` or ``--version`` (usage only)."""
    return bool(args) and not args[0].startswith("-") and not _USAGE_ONLY & set(args)


def cli_args(command: str) -> list[str] | None:
    """The words of *command*'s first CLI run that asks about the code, else of its first run; ``None`` with none."""
    runs = cli_runs(command)
    return next((a for a in runs if asks(a)), runs[0]) if runs else None


def cli_call(command: str) -> str | None:
    """The code-intel subcommand *command* runs in one of its segments (``""`` with none), or ``None``."""
    args = cli_args(command)
    return None if args is None else args[0] if args else ""


def no_answer(runs: Sequence[Sequence[str]], output: str | None, command: str = "") -> str | None:
    """Why a command's CLI runs (:func:`cli_runs`), none of which failed, brought back no answer about the code, or
    ``None``. None asked about the code (no subcommand, ``--help``, ``--version``: usage only); or its recorded output
    is empty (``2>/dev/null | head``: the error went away and the exit is head's), unless *command* sent stdout to a
    file, which a later command may read; or the output ends in the CLI's one error style (``Error: <message>`` and
    its ``Next:`` lines: cli.py's ``_fail``, or click's usage error), whose exit code a pipe hides; or, when the CLI
    ran once, its output starts with its usage or its error. A run that asked and the error of another run in one
    output (``a; b``) read as the later one's. *output* None: none was recorded (an older stream)."""
    text = output or ""
    lines = [x for x in text.splitlines() if x.strip()]
    first = gist(text)
    if not any(asks(a) for a in runs):
        return first if first.startswith(("Error:", "Usage:")) else "usage only: no answer about the code"
    if output is not None and not lines and not _STDOUT_TO_FILE.search(command):
        return "empty output: no answer about the code"
    told = [x for x in lines if not x.startswith("  Next:")]
    if told and told[-1].startswith("Error:"):
        return gist(told[-1])
    if len(runs) == 1 and first.startswith(("Error:", "Usage:")):
        return first
    return None


def runs_cli(command: str) -> bool:
    """Whether *command* runs the code-intel CLI in any of its segments."""
    return cli_call(command) is not None


def gist(text: str, width: int = 80) -> str:
    """An error's first words: its first non-blank line, spaces collapsed, at most *width* characters."""
    line = next((x for x in text.splitlines() if x.strip()), "")
    return " ".join(line.split())[:width]


@dataclass
class Draw:
    """What the sources say about one draw: code-intel calls through MCP and through the CLI, and whether its server
    failed to come up."""

    mcp: int = 0
    cli: int = 0
    relay: int = 0  # the review's own record of its relay's calls: the same MCP calls as the events, when both are read
    events: bool = False  # Codex's events of this draw were read: they say what the model got
    failed: int = 0  # code-intel calls that brought back no answer about the code: an error, or a failed command
    harness_error: list[str] = field(default_factory=list)
    failures: Counter[tuple[str, str]] = field(default_factory=Counter)  # (tool, the error's first words) -> calls

    def fail(self, tool: str, error: str, *, setup: bool = False) -> None:
        """Count a failed call; *setup*: it failed for the harness's setup, which is also a harness error."""
        self.failed += 1
        self.failures[(tool, gist(error) or (NO_REPOSITORY if setup else ""))] += 1
        if setup and SETUP_ERROR not in self.harness_error:
            self.harness_error.append(SETUP_ERROR)

    def mcp_calls(self) -> int:
        """The draw's MCP calls that brought back an answer. With Codex's events read, the events' count: the relay
        logs a call once its reply is ready, which Codex may have given up on (its tool timeout). Without, the relay's
        record. Never the sum of two records of the same calls."""
        return self.mcp if self.events else max(self.mcp, self.relay)

    def by_tool(self) -> dict[str, dict[str, Any]]:
        """The failed calls per tool: how many, and how many per error's first words."""
        out: dict[str, dict[str, Any]] = {}
        for (tool, error), n in sorted(self.failures.items()):
            row = out.setdefault(tool, {"count": 0, "errors": {}})
            row["count"] += n
            row["errors"][error] = n
        return out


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
    if isinstance(stats.get("model_prompt"), dict):  # a model review older than code_intel_context
        return PLAIN not in str((review or {}).get("model") or ""), "not the plain control"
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
        d.relay += sum(int(v) for v in (calls or {}).values())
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


def _finished(lines: Iterable[str]) -> Iterator[dict[str, Any]]:
    """Each finished item of a Codex event stream, once: an item also appears in its ``item.started`` and
    ``item.updated`` events, which are skipped."""
    for event in _decoded(lines):
        if isinstance(event, dict) and event.get("type", "item.completed") == "item.completed":
            item = event.get("item")
            if isinstance(item, dict):
                yield item


@dataclass(frozen=True)
class Call:
    """One code-intel call a model made: an MCP tool or the CLI (``kind``), the tool (``cli:<subcommand>`` for the
    CLI), its arguments, whether it brought back an answer (``ok``), the reply's text (the error's, when it failed),
    and ``status``: completed, failed, or no_repository (the server's folder has no git repository)."""

    kind: str
    tool: str
    args: dict[str, Any]
    ok: bool
    text: str
    status: str
    id: str | None = None


def calls(lines: Iterable[str], servers: Sequence[str] = SERVERS, fmt: str = "codex") -> Iterator[Call]:
    """Every code-intel call of one Codex call's event stream (``fmt`` codex: a ``CODE_INTEL_CODEX_EVENTS`` file) or
    of one Claude Code stream-json run (``fmt`` claude), in order."""
    if fmt == "codex":
        for item in _finished(lines):
            call = _codex_call(item, servers)
            if call is not None:
                yield call
    elif fmt == "claude":
        yield from _claude_calls([e for e in _decoded(lines) if isinstance(e, dict)], servers)
    else:
        raise ValueError(f"fmt is codex or claude, not {fmt!r}")


def _count(call: Call, d: Draw) -> None:
    if not call.ok:
        d.fail(call.tool, call.text, setup=call.status == NO_REPOSITORY)
    elif call.kind == "mcp":
        d.mcp += 1
    else:
        d.cli += 1


def count_codex(lines: Iterable[str], d: Draw, servers: Sequence[str]) -> None:
    """Add one Codex call's code-intel calls to *d*: MCP calls of a code-intel server (or of an unnamed one: the
    review's codex runs have no other), and commands that run the CLI. A call that failed (``status`` failed: no
    answer, or an answer that is an error) or a command that exited non-zero counts in ``failed``, not as a call."""
    for call in calls(lines, servers, "codex"):
        _count(call, d)


def _args(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {"raw": value}
    return dict(value) if isinstance(value, dict) else {}


def _all_text(node: Any) -> str:
    """Every text block of an answer, joined (a string is its own text)."""
    if isinstance(node, str):
        return node
    return "\n".join(str(x["text"]) for x in _dicts(node) if isinstance(x.get("text"), str))


def _codex_call(item: dict[str, Any], servers: Sequence[str]) -> Call | None:
    """The code-intel call a Codex item is (an MCP tool of a code-intel server, or a command running the CLI)."""
    if item.get("type") == "mcp_tool_call" and ours(str(item.get("server") or servers[0]), servers):
        ok = item.get("status", "completed") == "completed" and not item.get("error")
        setup = any(x.get("status") == NO_REPOSITORY for x in _dicts(item.get("result")))
        status = "completed" if ok else NO_REPOSITORY if setup else "failed"
        text = _all_text(item.get("result")) if ok else _item_error(item)
        return Call("mcp", str(item.get("tool") or "?"), _args(item.get("arguments")), ok, text, status, item.get("id"))
    command = _command(item.get("command")) if item.get("type") == "command_execution" else ""
    args = cli_args(command) if command else None
    if args is None:
        return None
    status, code, raw = item.get("status", "completed"), item.get("exit_code"), item.get("aggregated_output")
    output = str(raw or "")
    ran = status == "completed" and code in (0, None)
    why = no_answer(cli_runs(command), raw if isinstance(raw, str) else None, command) if ran else None
    text = why or output or ("" if ran else f"exit {code}" if code is not None else str(status))
    ok = ran and why is None
    sub = args[0] if args else ""
    return Call("cli", f"cli:{sub}", {"command": command}, ok, text, "completed" if ok else "failed", item.get("id"))


def _item_error(item: dict[str, Any]) -> str:
    """A failed MCP call's error: the transport's message, else the text of the error the tool answered."""
    error = item.get("error")
    if isinstance(error, dict) and error.get("message"):
        return str(error["message"])
    if error:
        return str(error)
    return next((str(x["text"]) for x in _dicts(item.get("result")) if isinstance(x.get("text"), str)), "")


def _command(cmd: Any) -> str:
    return " ".join(cmd) if isinstance(cmd, list) else str(cmd or "")


def from_events(folder: Path, draws: dict[int, Draw], servers: Sequence[str]) -> None:
    """Add each ``<draw>-<attempt>.jsonl`` file of a ``CODE_INTEL_CODEX_EVENTS`` folder to its draw."""
    for f in sorted(folder.glob("*.jsonl")):
        m = _EVENT_FILE.match(f.stem)
        if m:
            d = draws.setdefault(int(m[1]), Draw())
            d.events = True
            count_codex(f.read_text().splitlines(), d, servers)


def _tool(name: str, servers: Sequence[str]) -> bool:
    parts = name.split("__")
    return len(parts) >= 3 and parts[0] == "mcp" and ours(parts[1], servers)


def _claude_calls(events: list[dict[str, Any]], servers: Sequence[str]) -> Iterator[Call]:
    """The code-intel calls of a Claude Code run, each with its tool_result: an error result is a failed call."""
    results = {r.get("tool_use_id"): r for e in events for r in _dicts(e) if r.get("type") == "tool_result"}
    for use in (i for e in events for i in _dicts(e) if i.get("type") == "tool_use"):
        tool = _claude_tool(use, servers)
        if tool is None:
            continue
        result = results.get(use.get("id")) if use.get("id") is not None else None
        if result is None and use.get("id") is not None:
            continue  # its answer never came: the run was cut
        ok = not (result is not None and result.get("is_error"))
        text = "" if result is None else _all_text(result.get("content")) if ok else _result_text(result)
        why = _bash_no_answer(use, text) if ok and tool.startswith("cli:") and result is not None else None
        ok, text = why is None and ok, why or text
        status = "completed" if ok else NO_REPOSITORY if NO_REPOSITORY in text else "failed"
        yield Call("cli" if tool.startswith("cli:") else "mcp", tool, _args(use.get("input")), ok, text, status, use.get("id"))


def count_claude(lines: Iterable[str], d: Draw, servers: Sequence[str]) -> None:
    """Add a Claude Code stream-json run's code-intel calls to *d*, and a code-intel server that did not connect. A
    call whose ``tool_result`` is an error counts in ``failed``, not as a call."""
    events = [e for e in _decoded(lines) if isinstance(e, dict)]
    for event in events:
        for s in (event.get("mcp_servers") or []) if event.get("subtype") == "init" else []:
            if ours(str(s.get("name")), servers) and s.get("status") != "connected":
                d.harness_error.append(f"the code-intel MCP server is {s.get('status')}")
    for call in _claude_calls(events, servers):
        _count(call, d)


def _claude_tool(use: dict[str, Any], servers: Sequence[str]) -> str | None:
    """The code-intel tool a Claude tool_use calls (its MCP tool, or ``cli:<subcommand>`` in Bash), else ``None``."""
    name = str(use.get("name") or "")
    if _tool(name, servers):
        return name.split("__", 2)[2]
    sub = cli_call(str((use.get("input") or {}).get("command") or "")) if name == "Bash" else None
    return None if sub is None else f"cli:{sub}"


def _bash_no_answer(use: dict[str, Any], output: str) -> str | None:
    """:func:`no_answer` for a Bash tool_use that ran the CLI and the text of its result."""
    command = str((use.get("input") or {}).get("command") or "")
    return no_answer(cli_runs(command), output, command)


def _result_text(result: dict[str, Any]) -> str:
    content = result.get("content")
    if isinstance(content, str):
        return content
    return next((str(x["text"]) for x in _dicts(content) if isinstance(x.get("text"), str)), "")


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
    if d.mcp_calls() + d.cli:
        return f"{d.mcp_calls() + d.cli} code-intel call(s)"
    if d.failed:
        return f"no code-intel context injected, and all {d.failed} code-intel call(s) failed"
    return "no code-intel context injected and no code-intel call"


def carries(prompt: str, context: str) -> bool:
    """Whether *prompt* holds code-intel's *context* (its output that the harness says it injected), whole."""
    want = context.replace("\r\n", "\n").strip()
    return bool(want) and want in prompt.replace("\r\n", "\n")


def verdicts(review: dict[str, Any] | None, draws: dict[int, Draw], *, prompt: bool | None = None) -> dict[str, Any]:
    """Each draw's verdict, and the draws to retry. *prompt*: whether a harness's own prompt carried code-intel's
    context (:func:`carries`), for an arm whose review JSON does not say."""
    done, how = injected(review)
    if prompt is not None and not done:
        done, how = prompt, "prompt"
    ablation = is_ablation(review)
    rows = []
    for n in draw_numbers(review, draws):
        d = draws.get(n, Draw())
        valid = ablation or done is True or d.mcp_calls() + d.cli > 0
        why = _why(d, ablation, how if done else "")
        rows.append(
            {
                "draw": n,
                "valid": valid,
                "why": why,
                "mcp": d.mcp_calls(),
                "cli": d.cli,
                "failed": d.failed,
                "failed_by_tool": d.by_tool(),
                "harness_error": d.harness_error,
            }
        )
    retry = [r["draw"] for r in rows if not r["valid"]]
    return {"valid": not retry, "retry": retry, "injected": done, "injected_from": how or None, "draws": rows}


def capped(out: dict[str, Any], attempt: int, max_attempts: int) -> dict[str, Any]:
    """*out* with ``attempt`` and ``final``: an invalid draw at the last allowed attempt is not retried again."""
    final = not out["valid"] and attempt >= max_attempts
    verdict = f"invalid after {attempt} attempt(s): count it as invalid, do not retry" if final else None
    return out | {"attempt": attempt, "final": final, "verdict": verdict}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.review.draw_valid", description="Is each draw valid: did the model get code-intel's answers?"
    )
    parser.add_argument("--review", help="the review's JSON")
    parser.add_argument("--events", help="a CODE_INTEL_CODEX_EVENTS folder (Codex calls)")
    parser.add_argument("--stream", help="a Claude Code stream-json transcript (one draw)")
    parser.add_argument("--server", action="append", default=[], help="another name of the code-intel MCP server")
    parser.add_argument("--prompt", help="the prompt a harness sent (with --context: did code-intel's context reach it?)")
    parser.add_argument("--context", help="code-intel's output that the harness injected (review-context's markdown)")
    parser.add_argument("--attempt", type=int, default=1, help="which attempt of these draws this is (1 = the first)")
    parser.add_argument("--max-attempts", type=int, default=3, help="the draw and its retries (default 3)")
    args = parser.parse_args(argv)
    if not (args.review or args.events or args.stream or args.prompt):
        parser.error("give at least one of --review, --events, --stream, --prompt")
    servers = (*SERVERS, *(s.lower() for s in args.server))
    review = json.loads(Path(args.review).read_text()) if args.review else None
    draws: dict[int, Draw] = {}
    if review is not None:
        from_review(review, draws)
    if args.events:
        from_events(Path(args.events), draws, servers)
    if args.stream:
        count_claude(Path(args.stream).read_text().splitlines(), draws.setdefault(1, Draw()), servers)
    if bool(args.prompt) != bool(args.context):
        parser.error("--prompt and --context go together")
    shown = carries(Path(args.prompt).read_text(), Path(args.context).read_text()) if args.prompt else None
    out = capped(verdicts(review, draws, prompt=shown), args.attempt, args.max_attempts)
    print(json.dumps(out))
    return 0 if out["valid"] else 4 if out["final"] else 3


if __name__ == "__main__":
    sys.exit(main())
