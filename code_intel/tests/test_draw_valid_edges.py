"""eval/review/draw_valid.py at the edges of what a model's code-intel calls look like.

A draw with no injected context is valid only through a code-intel call that brought back an answer. Each strict
xfail is a call counted as an answer when it brought none (so an invalid draw is scored), or a real call not seen
(so a valid draw is retried). The guards pin what a fix must keep.
"""

from __future__ import annotations

import json

import pytest

from eval.review import draw_valid as dv

TOTAL = "shop/api.py:12 in checkout: total(cart)\n"  # a reply about the code


def event(kind, **fields):
    """One finished item of a ``codex exec --json`` stream."""
    return json.dumps({"type": "item.completed", "item": {"type": kind, **fields}})


def command(text: str, output: str = TOTAL, exit_code: int | None = 0, status: str = "completed") -> str:
    return event("command_execution", command=text, aggregated_output=output, exit_code=exit_code, status=status)


def counted(*lines):
    d = dv.Draw()
    dv.count_codex(list(lines), d, dv.SERVERS)
    return d


# -- the CLI: what is a call that brought back an answer --------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason="any run of the CLI counts, also one that only printed its usage")
@pytest.mark.parametrize(
    "text",
    ["code-intel --help", "code-intel", "code-intel --version", "bash -lc 'code-intel callers --help'"],
)
def test_the_clis_own_help_is_not_an_answer_about_the_code(text):
    """Usage text says nothing about the change. A draw whose only code-intel call was this got none of code-intel's
    answers, so with no injected context it is invalid."""
    assert counted(command(text, output="Usage: code-intel [OPTIONS] COMMAND [ARGS]...\n")).cli == 0


@pytest.mark.xfail(strict=True, reason="a wrapper the program finder does not know hides the CLI")
@pytest.mark.parametrize(
    "text",
    ["timeout 60 code-intel callers shop.cart.total", "timeout 120s python -m code_intel.cli why x", "nice -n 10 code-intel impact y"],
)
def test_a_cli_call_under_a_common_wrapper_counts(text):
    """``timeout`` is how a model caps a slow command; ``nice -n`` takes a value. The call ran and answered."""
    assert counted(command(text)).cli == 1


@pytest.mark.xfail(strict=True, reason="the pipe's exit code is the last program's: the CLI's error reads as an answer")
def test_a_cli_error_behind_a_pipe_is_a_failed_call():
    """``| head`` exits 0 whatever the CLI did. The output is the CLI's one error style (``Error: <message>``), so the
    call brought back no answer."""
    d = counted(command("code-intel callers shop.cart.total 2>&1 | head -40", output="Error: no graph for this repository\n"))
    assert (d.cli, d.failed) == (0, 1)


@pytest.mark.xfail(strict=True, reason="only status 'failed' or a non-zero exit is a failure: a declined command counts")
def test_a_declined_command_is_not_an_answer():
    """Codex marks a command it never ran ``declined``, with no exit code."""
    d = counted(command("code-intel callers shop.cart.total", output="", exit_code=None, status="declined"))
    assert d.cli == 0


@pytest.mark.parametrize(
    ("text", "output", "cli"),
    [
        ("code-intel callers shop.cart.total", TOTAL, 1),
        ("code-intel review-context A..B --format markdown | head -50", "# Review context\n" + TOTAL, 1),
        ("bash -lc 'cd /w && code-intel why shop.cart.total'", TOTAL, 1),
        ("rg -n 'Error:' code_intel/cli.py", "80: Error: <message>\n", 0),
    ],
)
def test_cli_calls_a_fix_must_keep(text, output, cli):
    """Guard: a call that answered counts, piped or wrapped in a shell; a search for the CLI's error text is no call."""
    assert counted(command(text, output=output)).cli == cli


# -- a Claude stream cut before the answer -----------------------------------------------------------------------------


def _claude(*, result):
    use = {"type": "tool_use", "id": "toolu_1", "name": "mcp__code-intel__callers", "input": {"symbol": "total"}}
    lines = [json.dumps({"type": "assistant", "message": {"content": [use]}})]
    if result is not None:
        lines.append(json.dumps({"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "toolu_1"} | result]}}))
    d = dv.Draw()
    dv.count_claude(lines, d, dv.SERVERS)
    return d


@pytest.mark.xfail(strict=True, reason="a tool_use with no tool_result counts as an answer")
def test_a_claude_call_whose_answer_never_came_is_not_counted():
    """The stream ends after the tool_use (the run was killed or timed out): the model never saw an answer. A Codex
    call cut the same way (``item.started`` only) is not counted."""
    assert _claude(result=None).mcp == 0


def test_a_claude_call_with_its_answer_counts_and_an_error_answer_fails():
    """Guard."""
    ok = _claude(result={"content": [{"type": "text", "text": TOTAL}]})
    bad = _claude(result={"is_error": True, "content": "unknown symbol"})
    assert (ok.mcp, ok.failed, bad.mcp, bad.failed) == (1, 0, 0, 1)


def test_a_codex_call_cut_before_its_answer_is_not_counted():
    """Guard: the Codex side of the same cut."""
    started = json.dumps({"type": "item.started", "item": {"type": "mcp_tool_call", "server": "code_intel", "tool": "callers"}})
    assert (counted(started).mcp, counted(started).failed) == (0, 0)


# -- the sources together ----------------------------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason="the review's record and the event stream are added, so each call counts twice")
def test_the_same_calls_from_the_review_and_the_events_count_once(tmp_path):
    """With --graph-tools, the relay's log (``stats.graph_tool_calls``) and Codex's events are two records of the same
    calls, numbered by the same draw counter (graph_tools.next_draw names both the relay and the events file). The
    validity is the same either way; the ``mcp`` count each draw row reports is doubled."""
    (tmp_path / "001-1.jsonl").write_text(
        "\n".join(event("mcp_tool_call", server="code_intel", tool="callers", status="completed") for _ in range(2))
    )
    draws: dict[int, dv.Draw] = {}
    dv.from_review({"stats": {"graph_tool_calls": [{"callers": 2}], "graph_tools_started": [True]}}, draws)
    dv.from_events(tmp_path, draws, dv.SERVERS)
    assert draws[1].mcp == 2
