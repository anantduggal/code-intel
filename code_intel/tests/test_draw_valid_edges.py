"""eval/review/draw_valid.py at the edges of what a model's code-intel calls look like.

A draw with no injected context is valid only through a code-intel call that brought back an answer. Each spec was a
strict xfail first: a call counted as an answer when it brought none (so an invalid draw is scored), or a real call not
seen (so a valid draw is retried). The guards pin what the fix keeps.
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


@pytest.mark.parametrize(
    "text",
    ["code-intel --help", "code-intel", "code-intel --version", "bash -lc 'code-intel callers --help'"],
)
def test_the_clis_own_help_is_not_an_answer_about_the_code(text):
    """Usage text says nothing about the change. A draw whose only code-intel call was this got none of code-intel's
    answers, so with no injected context it is invalid."""
    assert counted(command(text, output="Usage: code-intel [OPTIONS] COMMAND [ARGS]...\n")).cli == 0


@pytest.mark.parametrize(
    "text",
    ["timeout 60 code-intel callers shop.cart.total", "timeout 120s python -m code_intel.cli why x", "nice -n 10 code-intel impact y"],
)
def test_a_cli_call_under_a_common_wrapper_counts(text):
    """``timeout`` is how a model caps a slow command; ``nice -n`` takes a value. The call ran and answered."""
    assert counted(command(text)).cli == 1


def test_a_cli_error_behind_a_pipe_is_a_failed_call():
    """``| head`` exits 0 whatever the CLI did. The output is the CLI's one error style (``Error: <message>``), so the
    call brought back no answer."""
    d = counted(command("code-intel callers shop.cart.total 2>&1 | head -40", output="Error: no graph for this repository\n"))
    assert (d.cli, d.failed) == (0, 1)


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


# -- second pass, on the fixed check ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "output"),
    [
        ("bash -lc 'command -v code-intel && code-intel callers shop.cart.total'", "/w/.venv/bin/code-intel\n" + TOTAL),
        ("bash -lc 'code-intel --version; code-intel callers shop.cart.total'", "code-intel 0.9\n" + TOTAL),
    ],
    ids=["lookup-first", "version-first"],
)
def test_a_real_call_after_a_lookup_or_help_in_the_same_command_counts(text, output):
    """``command -v`` looks the program up and runs nothing; ``--version`` prints no answer. The call after it answered.
    Before the fix both counted (any run of the CLI did): a valid draw is now retried."""
    assert (counted(command(text, output=output)).cli, counted(command(text, output=output)).failed) == (1, 0)


def test_a_relay_call_codex_timed_out_is_not_an_answer(tmp_path):
    """The relay logs a call when its reply is ready; Codex may have given up on it first (its tool timeout), and its
    event says failed. The model never got that answer: with no other call and no injected context, the draw is
    invalid. When a draw has events, they say what the model got."""
    failed = event("mcp_tool_call", server="code_intel", tool="review_context", status="failed", error={"message": "request timed out"})
    (tmp_path / "001-1.jsonl").write_text(failed + "\n")
    review = {"stats": {"graph_tool_calls": [{"review_context": 1}], "graph_tools_started": [True]}}
    draws: dict[int, dv.Draw] = {}
    dv.from_review(review, draws)
    dv.from_events(tmp_path, draws, dv.SERVERS)
    assert dv.verdicts(review, draws)["draws"][0]["valid"] is False


def test_a_cli_error_after_another_segments_output_is_a_failed_call():
    d = counted(
        command("bash -lc 'echo == callers; code-intel callers x 2>&1 | head'", output="== callers\nError: no graph for this repository\n")
    )
    assert (d.cli, d.failed) == (0, 1)


# -- third pass ----------------------------------------------------------------------------------------------------------


@pytest.mark.xfail(strict=True, reason="a CLI run that printed nothing, its error sent to /dev/null and its exit hidden, counts")
def test_a_cli_run_whose_output_is_empty_is_not_an_answer():
    """``2>/dev/null`` drops the CLI's ``Error:`` and ``| head`` exits 0: the event records an empty output, so the
    model got nothing. (A run whose stdout went to a file is left to the owner: a later ``cat`` of it is the answer.)"""
    d = counted(command("bash -lc 'code-intel callers shop.cart.total 2>/dev/null | head -20'", output=""))
    assert (d.cli, d.failed) == (0, 1)
