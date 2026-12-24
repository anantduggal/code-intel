"""eval/review/draw_valid.py: a code-intel arm's draw is valid when code-intel's context was injected or the model
called code-intel at least once; otherwise it is retried, never scored."""

from __future__ import annotations

import json

import pytest

from eval.review import draw_valid as dv

pytestmark = pytest.mark.measuring


def review(**stats):
    return {"issues": [], "stats": stats}


def test_injected_context_makes_every_draw_valid():
    r = review(code_intel_context={"injected": True, "chars": 5200, "sha256": "x", "flags": 3}, model_prompt={"draws": 2})
    out = dv.verdicts(r, {})
    assert out["valid"] and out["retry"] == [] and [d["draw"] for d in out["draws"]] == [1, 2]
    assert out["injected_from"] == "code_intel_context" and "injected" in out["draws"][0]["why"]


def test_an_older_report_injected_unless_it_was_the_plain_control():
    """Before code_intel_context, every non-plain model review carried code-intel's graph section, even with 0 facts
    (a change that only adds functions nothing calls yet); the plain control is the one without."""
    new_fns = review(model_prompt={"chars": 9000, "facts": 0, "docs": 0, "draws": 1}) | {"model": "gpt-6 via codex"}
    assert dv.injected(new_fns) == (True, "not the plain control") and dv.verdicts(new_fns, {})["valid"]
    plain = review(model_prompt={"chars": 900, "facts": 0, "draws": 1}) | {"model": "gpt-6 via codex (plain: no code-intel)"}
    out = dv.verdicts(plain, {})
    assert (out["valid"], out["retry"]) == (False, [1])
    assert out["draws"][0]["why"] == "no code-intel context injected and no code-intel call"
    assert dv.injected({"stats": {"code_intel_context": {"injected": True, "chars": 0}}}) == (False, "code_intel_context")
    assert dv.injected({"stats": {}}) == (None, "")


def test_unit_review_injects_with_the_graph_and_the_ablation_is_valid_by_design():
    assert dv.verdicts(review(unit_review={"graph": True, "units": 4}), {})["valid"]
    out = dv.verdicts(review(unit_review={"graph": False, "units": 4}), {})
    assert out["valid"] and "ablation" in out["draws"][0]["why"]
    no_ctx = review(unit_review={"graph": False}, code_intel_context={"injected": False, "chars": 0})
    assert dv.verdicts(no_ctx, {})["valid"]  # the ablation stays valid whatever the context record says


def test_graph_tools_draws_are_judged_one_by_one_from_the_reviews_own_record():
    r = review(
        model_prompt={"facts": 0, "draws": 3},
        code_intel_context={"injected": False, "chars": 0},  # nothing injected: each draw stands on its own calls
        graph_tool_calls=[{"review_context": 1, "callers": 2}, {}, {}],
        graph_tools_started=[True, True, False],
    )
    draws: dict[int, dv.Draw] = {}
    dv.from_review(r, draws)
    out = dv.verdicts(r, draws)
    assert [(d["draw"], d["valid"], d["mcp"]) for d in out["draws"]] == [(1, True, 3), (2, False, 0), (3, False, 0)]
    assert out["retry"] == [2, 3] and out["draws"][2]["harness_error"] == ["the code-intel relay never came up"]


def _event(kind, **item):
    return json.dumps({"type": "item.completed", "item": {"type": kind, **item}})


def test_codex_events_count_code_intel_calls_per_draw(tmp_path):
    (tmp_path / "001-1.jsonl").write_text(_event("mcp_tool_call", server="code_intel", tool="review_context") + "\n")
    (tmp_path / "002-1.jsonl").write_text(
        _event("mcp_tool_call", server="github", tool="search")
        + "\n"
        + _event("command_execution", command="bash -lc 'rg -n total src'")
        + "\n"
    )
    (tmp_path / "002-2.jsonl").write_text(_event("command_execution", command=["bash", "-lc", "code-intel impact shop.cart.total"]) + "\n")
    (tmp_path / "003-1.jsonl").write_text(
        _event("command_execution", command="/work/.venv/bin/python -P -m code_intel.cli callers x") + "\n"
    )
    (tmp_path / "notes.jsonl").write_text(_event("mcp_tool_call", server="code_intel") + "\n")  # not a draw file
    draws: dict[int, dv.Draw] = {}
    dv.from_events(tmp_path, draws, dv.SERVERS)
    assert {n: (d.mcp, d.cli) for n, d in draws.items()} == {1: (1, 0), 2: (0, 1), 3: (0, 1)}


@pytest.mark.parametrize(
    ("command", "calls"),
    [
        ("code-intel review HEAD~1..HEAD", 1),
        ("cd /w && uv run code-intel callers x", 1),
        ("python3 -m code_intel.cli why y", 1),
        ("rg code-intel docs/", 0),
        ("cat code_intel/cli.py", 0),
        ("echo code-intel", 0),
        ("cd /repo && code-intel review-context A..B --format markdown", 1),
        ("code-intel review-context A..B --format markdown | head -50", 1),
        ("X=1 Y=2 code-intel why z", 1),
        ("uvx --from code-intel code-intel review-context A..B", 1),
        ("uv run -q --python 3.12 code-intel callers x", 1),
        ("(cd w; python -m code_intel.cli context y)", 1),
        ("echo $(code-intel why z)", 1),
        ("uv run ruff check code_intel/", 0),
        ("git log -- code-intel", 0),
        ("python -m pytest code_intel/tests", 0),
        ("bash -lc 'code-intel impact x'", 1),
        ('zsh -lc "cd /w && /w/.venv/bin/code-intel callers y"', 1),
        ("/w/.venv/bin/python -P -m code_intel.cli context z", 1),
        ("code-intel-helper run", 0),
    ],
)
def test_only_commands_that_run_the_cli_count(command, calls):
    d = dv.Draw()
    dv.count_codex([_event("command_execution", command=command)], d, dv.SERVERS)
    assert d.cli == calls


def test_a_claude_stream_counts_mcp_tools_and_cli_and_reports_a_failed_server():
    lines = [
        json.dumps({"type": "system", "subtype": "init", "mcp_servers": [{"name": "codeintel", "status": "failed"}]}),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "name": "mcp__codeintel__impact", "input": {}},
                        {"type": "tool_use", "name": "mcp__other__x", "input": {}},
                        {"type": "tool_use", "name": "Bash", "input": {"command": "code-intel why shop.cart.total"}},
                        {"type": "tool_use", "name": "Grep", "input": {"pattern": "code-intel "}},
                    ]
                },
            }
        ),
    ]
    d = dv.Draw()
    dv.count_claude(lines, d, dv.SERVERS)
    assert (d.mcp, d.cli, d.harness_error) == (1, 1, ["the code-intel MCP server is failed"])


def test_another_server_name_can_be_added():
    d = dv.Draw()
    dv.count_claude([json.dumps({"message": {"content": [{"type": "tool_use", "name": "mcp__ci__impact"}]}})], d, (*dv.SERVERS, "ci"))
    assert d.mcp == 1


def test_the_command_line_exits_3_when_a_draw_must_be_retried(tmp_path, capsys):
    plain = review(model_prompt={"facts": 0, "draws": 2}) | {"model": "m (plain: no code-intel)"}  # no injection
    (tmp_path / "r.json").write_text(json.dumps(plain))
    (tmp_path / "ev").mkdir()
    (tmp_path / "ev" / "001-1.jsonl").write_text(_event("mcp_tool_call", server="code_intel") + "\n")
    assert dv.main(["--review", str(tmp_path / "r.json"), "--events", str(tmp_path / "ev")]) == 3
    out = json.loads(capsys.readouterr().out)
    assert (out["valid"], out["retry"]) == (False, [2])
    (tmp_path / "ev" / "002-1.jsonl").write_text(_event("command_execution", command="code-intel context x") + "\n")
    assert dv.main(["--review", str(tmp_path / "r.json"), "--events", str(tmp_path / "ev")]) == 0
    with pytest.raises(SystemExit):
        dv.main([])


def test_retries_are_capped_and_a_draw_still_invalid_at_the_last_is_final(tmp_path, capsys):
    """A model with no reason to call code-intel calls it no more the next time: the loop stops, and the draw is
    counted as invalid, not dropped."""
    plain = review(model_prompt={"facts": 0, "draws": 1}) | {"model": "m (plain: no code-intel)"}
    (tmp_path / "r.json").write_text(json.dumps(plain))
    argv = ["--review", str(tmp_path / "r.json"), "--max-attempts", "3"]
    assert dv.main([*argv, "--attempt", "2"]) == 3 and json.loads(capsys.readouterr().out)["final"] is False
    assert dv.main([*argv, "--attempt", "3"]) == 4
    out = json.loads(capsys.readouterr().out)
    assert out["final"] and out["verdict"].startswith("invalid after 3 attempt") and out["retry"] == [1]


def test_a_codex_call_is_read_once_and_a_failed_one_is_no_answer():
    """Each item also appears in its started event; a call that failed (no answer, or an error as the answer, as
    detect_changes on an export with no .git) is not code-intel's answer."""
    lines = [
        json.dumps({"type": "item.started", "item": {"type": "mcp_tool_call", "server": "code_intel", "tool": "context"}}),
        _event("mcp_tool_call", server="code_intel", tool="context", status="completed"),
        _event("mcp_tool_call", server="code_intel", tool="detect_changes", status="failed"),
        _event("mcp_tool_call", server="code_intel", tool="impact", status="failed", error={"message": "closed"}),
        _event("command_execution", command="code-intel why x", exit_code=2, status="failed"),
        _event("command_execution", command="code-intel callers y", exit_code=0, status="completed"),
    ]
    d = dv.Draw()
    dv.count_codex(lines, d, dv.SERVERS)
    assert (d.mcp, d.cli, d.failed) == (1, 1, 3)


def test_a_draw_whose_every_code_intel_call_failed_is_invalid():
    d = dv.Draw()
    dv.count_codex([_event("mcp_tool_call", server="code_intel", tool="detect_changes", status="failed")] * 4, d, dv.SERVERS)
    out = dv.verdicts(None, {1: d})
    assert (out["valid"], out["draws"][0]["failed"]) == (False, 4)
    assert out["draws"][0]["why"] == "no code-intel context injected, and all 4 code-intel call(s) failed"


def test_a_claude_tool_result_error_is_a_failed_call():
    lines = [
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "mcp__code-intel__review_context", "input": {}},
                        {"type": "tool_use", "id": "t2", "name": "mcp__code-intel__impact", "input": {}},
                    ]
                },
            }
        ),
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "no git repository"},
                        {"type": "tool_result", "tool_use_id": "t2", "content": "3 callers"},
                    ]
                },
            }
        ),
    ]
    d = dv.Draw()
    dv.count_claude(lines, d, dv.SERVERS)
    assert (d.mcp, d.failed) == (1, 1)


def test_a_harness_prompt_proves_the_injected_context_reached_the_model(tmp_path, capsys):
    """An arm that injects review-context's output itself: valid only when that output is in the prompt it sent."""
    context = "## Code-intel review context\n\n- `shop.cart.total` returns None now; 2 callers.\n"
    assert dv.carries("Review this change.\r\n\n" + context.replace("\n", "\r\n") + "\nThe diff: ...", context)
    assert not dv.carries("Review this change. The diff: ...", context) and not dv.carries("anything", "  \n")
    (tmp_path / "ctx.md").write_text(context)
    (tmp_path / "sent.txt").write_text("Review this change.\n\n" + context)
    (tmp_path / "bare.txt").write_text("Review this change.\n")
    assert dv.main(["--prompt", str(tmp_path / "sent.txt"), "--context", str(tmp_path / "ctx.md")]) == 0
    assert json.loads(capsys.readouterr().out)["injected_from"] == "prompt"
    assert dv.main(["--prompt", str(tmp_path / "bare.txt"), "--context", str(tmp_path / "ctx.md")]) == 3
    with pytest.raises(SystemExit):
        dv.main(["--prompt", str(tmp_path / "sent.txt")])


def test_failed_calls_are_listed_by_tool_with_their_errors_first_words():
    """What an audit needs to tell a broken setup (an unknown ref: every call fails the same way) from a model's
    guesses (an ambiguous or unknown name)."""
    answer_error = {"content": [{"type": "text", "text": "error: unknown ref 'BASE'\n  (the export has no .git)"}], "isError": True}
    lines = [
        _event("mcp_tool_call", server="code_intel", tool="detect_changes", status="failed", result=answer_error),
        _event("mcp_tool_call", server="code_intel", tool="detect_changes", status="failed", result=answer_error),
        _event("mcp_tool_call", server="code_intel", tool="impact", status="failed", error={"message": "server closed"}),
        _event(
            "mcp_tool_call",
            server="code_intel",
            tool="callers",
            status="failed",
            result={"content": [{"type": "text", "text": "ambiguous name 'total': 3 symbols"}]},
        ),
        _event(
            "command_execution",
            command="cd /w && code-intel review-context A..B",
            exit_code=2,
            aggregated_output="\nError: unknown revision A\nusage: ...",
        ),
        _event("mcp_tool_call", server="code_intel", tool="context", status="completed"),
    ]
    d = dv.Draw()
    dv.count_codex(lines, d, dv.SERVERS)
    assert (d.mcp, d.failed) == (1, 5)
    assert d.by_tool() == {
        "callers": {"count": 1, "errors": {"ambiguous name 'total': 3 symbols": 1}},
        "cli:review-context": {"count": 1, "errors": {"Error: unknown revision A": 1}},
        "detect_changes": {"count": 2, "errors": {"error: unknown ref 'BASE'": 2}},
        "impact": {"count": 1, "errors": {"server closed": 1}},
    }
    row = dv.verdicts(None, {1: d})["draws"][0]
    assert row["valid"] and row["failed_by_tool"]["detect_changes"]["count"] == 2  # one call answered: valid


def test_a_claude_error_is_listed_under_its_tool():
    lines = [
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "mcp__code_intel__detect_changes", "input": {}},
                        {"type": "tool_use", "id": "t2", "name": "Bash", "input": {"command": "code-intel why total | head"}},
                    ]
                },
            }
        ),
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": "unknown ref BASE"},
                        {
                            "type": "tool_result",
                            "tool_use_id": "t2",
                            "is_error": True,
                            "content": [{"type": "text", "text": "Error: no graph"}],
                        },
                    ]
                },
            }
        ),
    ]
    d = dv.Draw()
    dv.count_claude(lines, d, dv.SERVERS)
    assert d.by_tool() == {
        "cli:why": {"count": 1, "errors": {"Error: no graph": 1}},
        "detect_changes": {"count": 1, "errors": {"unknown ref BASE": 1}},
    }
    assert dv.cli_call("uvx --from code-intel code-intel review-context A..B") == "review-context"
    assert dv.cli_call("python -m code_intel.cli") == "" and dv.cli_call("rg code-intel") is None


def test_a_no_repository_answer_is_the_harness_setup_not_the_model():
    """A git-reading tool on a server whose folder has no git repository (an exported tree) answers no_repository: the
    draw's failure is the setup's, reported as a harness error once, whatever the number of calls."""
    no_repo = {"structuredContent": {"status": "no_repository", "message": "no git repository at /work"}, "isError": True}
    d = dv.Draw()
    dv.count_codex(
        [_event("mcp_tool_call", server="code_intel", tool="detect_changes", status="failed", result=no_repo)] * 3, d, dv.SERVERS
    )
    assert (d.failed, d.harness_error) == (3, [dv.SETUP_ERROR])
    assert d.by_tool() == {"detect_changes": {"count": 3, "errors": {"no_repository": 3}}}
    c = dv.Draw()
    lines = [
        json.dumps({"message": {"content": [{"type": "tool_use", "id": "t1", "name": "mcp__code_intel__diff_impact", "input": {}}]}}),
        json.dumps(
            {
                "message": {
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "is_error": True, "content": '{"status": "no_repository"}'}]
                }
            }
        ),
    ]
    dv.count_claude(lines, c, dv.SERVERS)
    assert c.harness_error == [dv.SETUP_ERROR] and c.failed == 1
    other = dv.Draw()
    dv.count_codex(
        [
            _event(
                "mcp_tool_call",
                server="code_intel",
                tool="callers",
                status="failed",
                result={"content": [{"type": "text", "text": "ambiguous name"}]},
            )
        ],
        other,
        dv.SERVERS,
    )
    assert other.harness_error == []  # a model's guess is not the setup


def test_calls_yields_each_code_intel_call_with_its_arguments_and_reply():
    """The one parser other tools read code-intel's replies through (the answer audit's places)."""
    codex = [
        json.dumps({"type": "item.started", "item": {"type": "mcp_tool_call", "server": "code_intel", "tool": "callers"}}),
        _event(
            "mcp_tool_call",
            id="i1",
            server="code_intel",
            tool="callers",
            arguments={"symbol": "shop.cart.total"},
            status="completed",
            result={"content": [{"type": "text", "text": "2 callers:"}, {"type": "text", "text": "shop/api.py:5"}]},
        ),
        _event(
            "mcp_tool_call",
            id="i2",
            server="code_intel",
            tool="detect_changes",
            arguments='{"base": "A"}',
            status="failed",
            result={"structuredContent": {"status": "no_repository"}, "isError": True},
        ),
        _event("command_execution", id="i3", command="code-intel why total", exit_code=0, status="completed", aggregated_output="why: ..."),
        _event("mcp_tool_call", id="i4", server="github", tool="search"),
    ]
    got = list(dv.calls(codex, dv.SERVERS, "codex"))
    assert [(c.kind, c.tool, c.ok, c.status, c.id) for c in got] == [
        ("mcp", "callers", True, "completed", "i1"),
        ("mcp", "detect_changes", False, "no_repository", "i2"),
        ("cli", "cli:why", True, "completed", "i3"),
    ]
    assert got[0].args == {"symbol": "shop.cart.total"} and got[0].text == "2 callers:\nshop/api.py:5"
    assert got[1].args == {"base": "A"} and got[2].args == {"command": "code-intel why total"} and got[2].text == "why: ..."
    claude = [
        json.dumps(
            {"message": {"content": [{"type": "tool_use", "id": "t1", "name": "mcp__codeintel__impact", "input": {"symbol": "x"}}]}}
        ),
        json.dumps(
            {"message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": [{"type": "text", "text": "3 sites"}]}]}}
        ),
    ]
    (one,) = dv.calls(claude, dv.SERVERS, "claude")
    assert (one.kind, one.tool, one.args, one.ok, one.text, one.status) == ("mcp", "impact", {"symbol": "x"}, True, "3 sites", "completed")
    with pytest.raises(ValueError):
        list(dv.calls([], dv.SERVERS, "gemini"))


def _ran(command, output="shop/api.py:12 in checkout\n", **item):
    d = dv.Draw()
    dv.count_codex([_event("command_execution", command=command, aggregated_output=output, exit_code=0, **item)], d, dv.SERVERS)
    return d


@pytest.mark.parametrize(
    ("command", "cli"),
    [
        ("timeout -s KILL 60 code-intel callers x", 1),  # an option with its value, then the duration
        ("/usr/bin/timeout --preserve-status 30 code-intel why y", 1),
        ("nice -5 code-intel callers x", 1),
        ("sudo -u ci env -u HOME code-intel impact z", 1),
        ("timeout 60 rg -n code-intel src", 0),  # code-intel is rg's argument
        ("nice -n 10 python -m code_intel callers x", 1),
    ],
)
def test_wrappers_are_skipped_with_their_options_and_values(command, cli):
    assert _ran(command).cli == cli


def test_a_cli_run_that_printed_only_its_usage_or_an_error_fails_with_its_error_line():
    """Click prints a usage error as its usage, then ``Error:``; cli.py's own errors are ``Error: <message>``, then
    ``Next:``. Either way no answer about the code, listed under the call with its error line (usage alone: a note
    that it was usage only). A warning before an answer is still an answer."""
    usage = "Usage: code-intel callers [OPTIONS] SYMBOL\nTry 'code-intel callers --help' for help.\n\nError: No such option: --x\n"
    d = _ran("code-intel callers --x shop.cart.total | head", usage)
    assert (d.cli, d.failed, d.by_tool()["cli:callers"]["errors"]) == (0, 1, {"Error: No such option: --x": 1})
    assert _ran("code-intel --help", "").by_tool() == {"cli:--help": {"count": 1, "errors": {"usage only: no answer about the code": 1}}}
    assert _ran("code-intel callers x 2>&1", "Warning: --frontend is deprecated\nshop/api.py:12 in checkout\n").cli == 1


def test_a_claude_bash_run_of_the_cli_that_printed_an_error_is_a_failed_call():
    """Bash's result is no error when a pipe exits 0: the CLI's ``Error:`` line says it brought back no answer."""
    use = {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "code-intel callers x 2>&1 | head"}}
    result = {"type": "tool_result", "tool_use_id": "t1", "content": "Error: no graph at '.code-intel/graph.db'.\n"}
    lines = [
        json.dumps({"type": "assistant", "message": {"content": [use]}}),
        json.dumps({"type": "user", "message": {"content": [result]}}),
    ]
    d = dv.Draw()
    dv.count_claude(lines, d, dv.SERVERS)
    assert (d.cli, d.failed) == (0, 1)


def test_a_draw_with_events_is_judged_by_them_and_the_reviews_record_stands_in_for_one_without(tmp_path):
    """Two records of the same MCP calls, never added: the events say what the model got (draws 1 and 2), and the
    relay's record counts for a draw whose events were not kept (draw 3)."""
    r = review(
        model_prompt={"draws": 3},
        code_intel_context={"injected": False, "chars": 0},
        graph_tool_calls=[{"callers": 3}, {}, {"impact": 2}],
        graph_tools_started=[True, True, True],
    )
    (tmp_path / "001-1.jsonl").write_text(_event("mcp_tool_call", server="code_intel", tool="callers", status="completed"))
    (tmp_path / "002-1.jsonl").write_text(_event("mcp_tool_call", server="code_intel", tool="impact", status="completed"))
    draws: dict[int, dv.Draw] = {}
    dv.from_review(r, draws)
    dv.from_events(tmp_path, draws, dv.SERVERS)
    out = dv.verdicts(r, draws)
    assert [(d["draw"], d["valid"], d["mcp"]) for d in out["draws"]] == [(1, True, 1), (2, True, 1), (3, True, 2)]


@pytest.mark.parametrize(
    ("command", "output", "cli"),
    [
        # a lookup runs nothing, and a redirect is no subcommand
        ("command -v code-intel >/dev/null && code-intel callers x", "shop/api.py:12\n", 1),
        ("command -v code-intel", "/w/.venv/bin/code-intel\n", 0),
        ("code-intel >/dev/null 2>&1", "", 0),
        # two runs that asked, the later one failed: its error ends the output
        ("code-intel callers a; code-intel callers b", "shop/api.py:12\nError: no symbol b\n  Next: code-intel search b\n", 0),
        # the CLI's error in the middle of another run's answer is that run's, not the output's end
        ("code-intel callers a; code-intel callers b", "Error: no symbol a\nshop/api.py:12\n", 1),
    ],
)
def test_each_run_of_the_cli_in_a_command_is_judged(command, output, cli):
    assert _ran(command, output).cli == cli


@pytest.mark.parametrize(
    ("command", "output", "cli"),
    [
        ("code-intel callers x 2>/dev/null | head -20", "", 0),  # nothing came back
        ("code-intel callers x > /dev/null", "", 0),
        ("code-intel callers x > /tmp/callers.txt", "", 1),  # sent to a file a later command may read: not judged
        ("code-intel callers x >> out.txt 2>&1", "", 1),
        ("code-intel callers x", None, 1),  # no output recorded (an older stream): the run counts
    ],
)
def test_a_cli_run_that_printed_nothing_is_no_answer_unless_it_wrote_a_file(command, output, cli):
    item = {"command": command, "exit_code": 0} | ({} if output is None else {"aggregated_output": output})
    d = dv.Draw()
    dv.count_codex([_event("command_execution", **item)], d, dv.SERVERS)
    assert d.cli == cli


def test_a_symbol_in_angle_brackets_is_an_argument_not_a_redirect():
    assert dv.cli_runs("code-intel callers '<lambda>' 2>&1 > out.txt") == [["callers", "<lambda>"]]
