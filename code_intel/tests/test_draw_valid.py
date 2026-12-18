"""eval/review/draw_valid.py: a code-intel arm's draw is valid when code-intel's context was injected or the model
called code-intel at least once; otherwise it is retried, never scored."""

from __future__ import annotations

import json

import pytest

from eval.review import draw_valid as dv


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
