"""Tests for the agent A/B harness (eval/agent_ab): scorer, transcript parser, report, task files, and one
end-to-end batch through run.py with a fake claude binary on a tiny shop-domain repo (arm A: no code-intel)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
AB = ROOT / "eval" / "agent_ab"
sys.path.insert(0, str(AB))

import report  # noqa: E402
import run  # noqa: E402
from score import extract_answer, parse_item, score_items  # noqa: E402

FILES = {"src/shop/cart.py", "src/shop/checkout.py", "tests/test_cart.py"}


def test_parse_item_normalises_paths_and_symbols():
    assert parse_item("src/shop/cart.py:Cart.total").key() == "src/shop/cart.py:Cart.total"
    assert parse_item("./src/shop/cart.py::Cart.total()").key() == "src/shop/cart.py:Cart.total"
    assert parse_item("`src/shop/cart.py:shop.cart.Cart.total`").key() == "src/shop/cart.py:Cart.total"
    assert parse_item("src/shop/cart.py:42:Cart.total").key() == "src/shop/cart.py:Cart.total"
    assert parse_item("/tmp/ab-x/shop/src/shop/cart.py:Cart.total", FILES).key() == "src/shop/cart.py:Cart.total"
    assert parse_item("shop/cart.py:Cart.total", FILES).key() == "src/shop/cart.py:Cart.total"
    assert parse_item("src/shop/cart.py:<module>").symbol == "<module>"
    assert parse_item("no separator") is None
    assert parse_item("src/shop/cart.py:42") is None


def test_score_strict_vs_lenient_and_one_to_one():
    truth = ["src/shop/cart.py:Cart.total", "src/shop/checkout.py:checkout", "src/shop/cart.py:Cart.add"]
    pred = ["src/shop/cart.py:total", "src/shop/checkout.py:checkout", "src/shop/checkout.py:checkout",
            "src/shop/cart.py:Cart.remove"]
    s = score_items(pred, truth, FILES)
    assert s["strict"]["tp"] == 1 and s["strict"]["fp"] == 2
    assert s["lenient"]["tp"] == 2 and s["lenient"]["fp"] == 1 and s["lenient"]["fn"] == 1
    assert s["lenient"]["f1"] == pytest.approx(2 * (2 / 3) * (2 / 3) / (4 / 3), abs=1e-3)


def test_lenient_bare_name_needs_a_unique_truth_match():
    truth = ["src/shop/cart.py:Cart.total", "src/shop/cart.py:Order.total"]
    s = score_items(["src/shop/cart.py:total"], truth, FILES)
    assert s["lenient"]["tp"] == 0  # ambiguous: two truth items end with .total


def test_empty_truth_and_empty_answer_is_perfect():
    s = score_items([], [], FILES)
    assert s["lenient"]["f1"] == 1.0
    assert score_items(["src/shop/cart.py:Cart"], [], FILES)["lenient"]["f1"] == 0.0


def test_extract_answer_takes_the_last_json_block():
    text = 'first ```json\n{"answer": ["a.py:x"]}\n``` then\n```json\n{"answer": ["b.py:y", "c.py:z"]}\n```'
    assert extract_answer(text) == (["b.py:y", "c.py:z"], "fenced")
    assert extract_answer('the answer is ["a.py:x"]')[0] == ["a.py:x"]
    assert extract_answer("no json here")[0] is None


def test_parse_stream_counts_tokens_turns_and_code_intel_calls():
    lines = [
        json.dumps({"type": "system", "subtype": "init", "tools": ["Read", "mcp__codeintel__impact"],
                    "mcp_servers": [{"name": "codeintel", "status": "connected"}], "model": "m"}),
        json.dumps({"type": "assistant", "message": {"id": "1", "usage": {"input_tokens": 3, "output_tokens": 4},
                                                     "content": [{"type": "tool_use", "name": "mcp__codeintel__impact"},
                                                                 {"type": "tool_use", "name": "Grep"}]}}),
        json.dumps({"type": "result", "subtype": "success", "num_turns": 3, "total_cost_usd": 0.5, "result": "ok",
                    "usage": {"input_tokens": 10, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30,
                              "output_tokens": 40}}),
    ]
    p = run.parse_stream(lines)
    assert p["tokens"] == {"input": 10, "cache_creation": 20, "cache_read": 30, "output": 40, "total_in": 60,
                           "total": 100}
    assert p["num_turns"] == 3 and p["used_ci"] and p["ci_sequence"] == ["impact"]
    assert p["tool_calls"] == {"mcp__codeintel__impact": 1, "Grep": 1}
    assert p["mcp_status"] == {"codeintel": "connected"} and p["ci_tools_listed"] == ["impact"]


def test_claude_argv_arms():
    class A:
        claude_bin, model, max_turns, isolation, effort, max_budget_usd = "claude", "m", 5, "settings", "", 0

    a = run.claude_argv(A, "A", "q", Path("/x/mcp.json"))
    c = run.claude_argv(A, "C", "q", Path("/x/mcp.json"))
    assert "--strict-mcp-config" in a and "--append-system-prompt" not in a
    assert "mcp__codeintel" not in a[a.index("--allowedTools") + 1]
    assert "mcp__codeintel" in c[c.index("--allowedTools") + 1]
    assert c[c.index("--append-system-prompt") + 1] == run.STEERING_NOTE
    assert a[a.index("--tools") + 1] == "Read,Grep,Glob,Bash"
    assert run.mcp_config("A", "py", None) == {"mcpServers": {}}


def test_task_files_are_well_formed():
    fixtures = run.load_fixtures()
    tasks = run.load_tasks([str(AB / "tasks" / "*.yaml")])
    assert len(tasks) >= 5
    for t in tasks:
        assert t["repo"] in fixtures
        assert t["truth"]["source"] in {"hand", "labels", "oracle"}
        assert t["truth"].get("evidence"), t["id"]
        for item in t["truth"]["items"]:
            assert parse_item(item) is not None, (t["id"], item)
    assert sum(1 for t in tasks if t.get("smoke")) == 5


def test_end_to_end_batch_with_fake_claude(tmp_path):
    """run.py on a tiny local git repo, arm A, 2 seeds, with a fake claude; then report.py."""
    repo = tmp_path / "shop"
    (repo / "src" / "shop").mkdir(parents=True)
    (repo / "src" / "shop" / "cart.py").write_text("class Cart:\n    def total(self):\n        return 0\n")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com"}
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, env=env)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, env=env, capture_output=True,
                         text=True).stdout.strip()
    fx = tmp_path / "fixtures.yaml"
    fx.write_text(yaml.safe_dump({"shop": {"url": str(repo), "sha": sha, "describe": "a tiny shop library"}}))
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "t.yaml").write_text(yaml.safe_dump({
        "id": "shop-who-calls", "repo": "shop", "class": "who-calls", "question": "Who calls Cart.total?",
        "truth": {"items": ["src/shop/cart.py:Cart.total"], "source": "hand", "evidence": ["x"]}}))
    out = tmp_path / "out"
    cmd = [sys.executable, str(AB / "run.py"), "--tasks", str(tmp_path / "tasks" / "*.yaml"), "--fixtures", str(fx),
           "--arms", "A", "--seeds", "2", "--out", str(out), "--cache", str(tmp_path / "cache"),
           "--claude-bin", str(AB / "testdata" / "fake_claude.py")]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr + r.stdout
    rows = [json.loads(x) for x in (out / "results.jsonl").read_text().splitlines()]
    assert len(rows) == 2 and all(x["f1"] == 1.0 and x["answer_ok"] and not x["used_ci"] for x in rows)
    assert rows[0]["tokens"]["total_in"] == 2015 and rows[0]["num_turns"] == 2
    # resumable: a second invocation runs nothing new
    r2 = subprocess.run(cmd, env=env, capture_output=True, text=True)
    assert "0 runs (2 already done)" in r2.stdout
    md, data = report.build(report.load([str(out)]))
    assert data["arms"]["A"]["f1"] == 1.0 and "| A | 2 | 0 |" in md


def test_report_paired_deltas_and_ci():
    rows = []
    for i in range(6):
        for arm, f1, tok in (("A", 0.5, 1000), ("B", 0.7, 600)):
            rows.append({"task_id": f"t{i}", "class": "who-calls" if i < 3 else "impact", "arm": arm, "seed": 1,
                         "model": "m", "ci_version": "v", "f1": f1, "answer_ok": True,
                         "tokens": {"total_in": tok, "output": 10}, "num_turns": 3, "used_ci": arm == "B",
                         "n_ci_calls": 1 if arm == "B" else 0, "ci_sequence": ["impact"] if arm == "B" else []})
    md, data = report.build(rows)
    d = data["deltas"]["B-A"]
    assert d["f1"]["mean"] == pytest.approx(0.2) and d["f1"]["ci95"][0] == pytest.approx(0.2)
    assert d["tok_in"]["rel_pct"] == pytest.approx(-40.0)
    assert d["f1_wtl"] == [6, 0, 0]
    assert data["arms"]["B"]["adoption_pct"] == 100.0


def test_f1_at_k_scores_only_the_first_k_ranked_items():
    truth = [f"src/shop/cart.py:f{i}" for i in range(6)]
    pred = ["src/shop/cart.py:f0", "src/shop/cart.py:f1", "src/shop/cart.py:x", "src/shop/cart.py:f2",
            "src/shop/cart.py:y", "src/shop/cart.py:z"]
    s = score_items(pred, truth, FILES, k=3)
    assert s["at_k"]["tp"] == 2 and s["at_k"]["fp"] == 1 and s["at_k"]["k"] == 3
    assert s["at_k"]["recall_norm"] == pytest.approx(2 / 3, abs=1e-3)
    assert s["lenient"]["tp"] == 3  # the unranked set score still sees the whole list
    assert "at_k" not in score_items(pred, truth, FILES)


def test_impact_tasks_are_graded_at_fixed_k_and_prompted_to_rank():
    t = {"id": "x", "class": "impact", "question": "q?", "truth": {"items": []}}
    assert run.task_k(t) == run.RANKED_K
    assert run.task_k({**t, "class": "who-calls"}) is None
    assert run.task_k({**t, "scoring": {"metric": "set_f1"}}) is None
    assert "only the first 10 items are scored" in run.build_prompt(t, {"describe": "a shop"})


def test_parse_stream_records_turn_one_prompt_size():
    lines = [json.dumps({"type": "assistant", "message": {"id": m, "usage": {"input_tokens": 2,
                                                                             "cache_creation_input_tokens": c,
                                                                             "cache_read_input_tokens": r},
                                                          "content": []}})
             for m, c, r in (("a", 100, 900), ("a", 100, 900), ("b", 50, 1000))]
    p = run.parse_stream(lines)
    assert p["first_turn_in"] == 1002 and p["n_requests"] == 2 and p["per_request_in"] == [1002, 1052]


def test_check_tasks_catches_bad_evidence(tmp_path):
    import check_tasks

    (tmp_path / "src" / "shop").mkdir(parents=True)
    (tmp_path / "src" / "shop" / "cart.py").write_text(
        "class Cart:\n    def total(self):\n        return self.subtotal()\n\n    def subtotal(self):\n        return 0\n")
    good = {"id": "t", "class": "who-calls", "question": "Who calls subtotal?",
            "truth": {"items": ["src/shop/cart.py:Cart.total"],
                      "evidence": ["src/shop/cart.py:3 return self.subtotal() (Cart.total)"]}}
    assert check_tasks.check(good, tmp_path) == ([], [])
    bad_line = {**good, "truth": {**good["truth"], "evidence": ["src/shop/cart.py:6 return self.subtotal() (Cart.total)"]}}
    errs, _ = check_tasks.check(bad_line, tmp_path)
    assert any("does not match" in e for e in errs) and any("without evidence" in e for e in errs)
    not_a_def = {**good, "truth": {**good["truth"], "items": ["src/shop/cart.py:Cart.missing"]}}
    assert any("not a def" in e for e in check_tasks.check(not_a_def, tmp_path)[0])
    leak = {**good, "class": "localization", "question": "Where is total computed?"}
    assert any("names an answer" in w for w in check_tasks.check(leak, tmp_path)[1])


def test_mcp_server_never_imports_the_subject_repos_packages(tmp_path):
    """B/C start the server in the subject checkout. full1: on the code-intel subject `python -m` imported the
    subject's own (old) code_intel/ and every B/C run there had no server."""
    (tmp_path / "code_intel").mkdir()
    (tmp_path / "code_intel" / "__init__.py").write_text('raise SystemExit("shadowed by the subject repo")\n')
    args = run.mcp_config("B", sys.executable, Path("/x/graph.db"))["mcpServers"]["codeintel"]["args"]
    assert args[:3] == ["-P", "-m", "code_intel.mcp.server"]
    r = subprocess.run([sys.executable, *args[:3], "--help"], cwd=tmp_path, capture_output=True, text=True)
    assert r.returncode == 0 and "Usage" in r.stdout, r.stderr[-300:]


def test_mcp_not_connected_is_a_harness_error():
    ok = {"has_init": True, "mcp_status": {"codeintel": "connected"}}
    bad = {"has_init": True, "mcp_status": {"codeintel": "failed"}}
    assert run.mcp_problem("B", ok) == "" and run.mcp_problem("A", bad) == ""
    assert "failed" in run.mcp_problem("C", bad) and run.mcp_problem("P", {"has_init": True, "mcp_status": {}})
    assert run.mcp_problem("B", {"has_init": False}) == ""  # no init event: a crash, reported elsewhere


def test_tool_search_flag_allows_deferred_mcp_tools():
    class A:
        claude_bin, model, max_turns, isolation, effort, max_budget_usd, tool_search = "c", "m", 5, "settings", "", 0, True

    b = run.claude_argv(A, "B", "q", Path("/x/mcp.json"))
    assert b[b.index("--tools") + 1] == "Read,Grep,Glob,Bash,ToolSearch"
    assert "ToolSearch" in b[b.index("--allowedTools") + 1].split(",")


def test_sanity_tasks_force_one_tool_call():
    tasks = run.load_tasks([str(AB / "sanity" / "*.yaml")])
    assert len(tasks) >= 3
    for t in tasks:
        assert t["tier"] == "sanity"
        if t["sanity_tool"] == "Grep":  # the Grep-hook gate: arm G, with arm A as the no-hook control
            assert t["arms"] == ["A", "G"] and "Grep tool" in t["question"]
        else:
            assert t["arms"] == ["B", "C", "P", "S"] and f"mcp__codeintel__{t['sanity_tool']}" in t["question"]


def test_sanity_gate_judges_each_arm_on_its_own_tasks():
    import sanity_check  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    grep = {"sanity_tool": "Grep", "seed": 1, "task_id": "t"}
    mcp = {"sanity_tool": "context", "seed": 1, "task_id": "t"}
    assert sanity_check.verdict({**grep, "arm": "G", "tool_calls": {"Grep": 1},
                                 "hook_events": {"PostToolUse": 1}}) == ""
    assert "did not fire" in sanity_check.verdict({**grep, "arm": "G", "tool_calls": {"Grep": 1}})
    assert "control" in sanity_check.verdict({**grep, "arm": "A", "hook_events": {"PostToolUse": 1}})
    assert sanity_check.verdict({**grep, "arm": "A"}) == ""
    assert sanity_check.verdict({**grep, "arm": "B"}) is None and sanity_check.verdict({**mcp, "arm": "G"}) is None
    assert "returned an error" in sanity_check.verdict({**mcp, "arm": "P", "used_ci": True, "ci_errors": 1})


def test_arm_s_runs_code_intel_setup_in_the_work_dir(tmp_path):
    """Arm S end to end on a tiny repo: graph build, preflight, `code-intel setup`, the fake agent sees its .mcp.json."""
    repo = tmp_path / "shop"
    (repo / "src" / "shop").mkdir(parents=True)
    (repo / "src" / "shop" / "cart.py").write_text(
        "class Cart:\n    def total(self):\n        return self.subtotal()\n\n    def subtotal(self):\n        return 0\n")
    # The server starts in the fixture checkout. Use this tree and pytest's
    # interpreter even when the environment is shared and has no editable install.
    env = {**os.environ, "PYTHONPATH": str(ROOT), "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "FAKE_ANSWER": '["src/shop/cart.py:Cart.total"]'}
    for cmd in (["git", "init", "-q", str(repo)], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo if cmd[1] != "init" else None, check=True, env=env)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, env=env, capture_output=True,
                         text=True).stdout.strip()
    fx = tmp_path / "fixtures.yaml"
    fx.write_text(yaml.safe_dump({"shop": {"url": str(repo), "sha": sha, "describe": "a tiny shop library"}}))
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "t.yaml").write_text(yaml.safe_dump({
        "id": "shop-who-calls", "repo": "shop", "class": "who-calls", "question": "Who calls Cart.subtotal?",
        "truth": {"items": ["src/shop/cart.py:Cart.total"], "source": "hand", "evidence": ["x"]}}))
    out = tmp_path / "out"
    cmd = [sys.executable, str(AB / "run.py"), "--tasks", str(tmp_path / "tasks" / "*.yaml"), "--fixtures", str(fx),
           "--arms", "A,S", "--ci-python", sys.executable, "--seeds", "1", "--out", str(out), "--cache", str(tmp_path / "cache"),
           "--claude-bin", str(AB / "testdata" / "fake_claude.py")]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:] + r.stdout[-2000:]
    assert "[preflight] shop: MCP server answers initialize" in r.stdout
    rows = {x["arm"]: x for x in map(json.loads, (out / "results.jsonl").read_text().splitlines())}
    s = rows["S"]
    assert not s.get("harness_error"), s.get("harness_error")
    assert s["used_ci"] and s["mcp_status"] == {"codeintel": "connected"} and s["f1"] == 1.0
    assert 10 <= s["setup_rules_lines"] <= 120 and "created   CLAUDE.md" in s["setup_output"]
    assert not rows["A"]["used_ci"]


def test_report_setup_section_pairs_s_against_b():
    rows = []
    for i in range(4):
        for arm, used, first, f1 in (("A", False, 100, 0.5), ("B", False, 200, 0.5), ("S", True, 900, 0.8)):
            rows.append({"task_id": f"t{i}", "class": "impact", "arm": arm, "seed": 1, "model": "m", "ci_version": "v",
                         "f1": f1, "answer_ok": True, "tokens": {"total_in": 1000, "output": 10}, "num_turns": 3,
                         "first_turn_in": first, "n_requests": 2, "used_ci": used, "n_ci_calls": int(used),
                         "ci_sequence": ["impact"] if used else []})
    md, data = report.build(rows)
    assert "## Setup effect: arm S vs B and C" in md
    assert data["setup"]["S-B"]["adoption_pts"]["mean"] == pytest.approx(100.0)
    assert data["setup"]["S-B"]["f1"]["mean"] == pytest.approx(0.3)
    assert data["setup"]["rules_block_turn1_tokens"] == pytest.approx(700.0)


def test_ci_ref_needs_src_and_sha(tmp_path):
    for bad in ("d5d1d2c", "https://example.com/repo.git@d5d1d2c", "@abcdef1"):
        with pytest.raises(SystemExit):
            run.ensure_ci_ref(tmp_path, bad)


def test_parse_stream_counts_errors_of_code_intel_calls_only():
    lines = [
        json.dumps({"type": "assistant", "message": {"id": "1", "usage": {}, "content": [
            {"type": "tool_use", "id": "t1", "name": "mcp__codeintel__impact"},
            {"type": "tool_use", "id": "t2", "name": "Grep"}]}}),
        json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "is_error": True},
            {"type": "tool_result", "tool_use_id": "t2", "is_error": True}]}}),
    ]
    p = run.parse_stream(lines)
    assert p["tool_errors"] == 2 and p["ci_errors"] == 1


def test_placebo_replies_validate_against_output_schema(tmp_path):
    """A placebo tool copied with the real tool's outputSchema must still answer without an error (sanity1 found
    every placebo call failing with 'outputSchema defined but no structured output returned')."""
    import asyncio

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from mcp.types import TextContent

    out_schema = {"properties": {"result": {"title": "Result", "type": "string"}}, "required": ["result"],
                  "title": "contextOutput", "type": "object"}
    specs = tmp_path / "specs.json"
    specs.write_text(json.dumps({"server_name": "code-intel", "tools": [
        {"name": "context", "description": "d", "inputSchema": {"type": "object", "properties": {}},
         "outputSchema": out_schema},
        {"name": "plain", "description": "d", "inputSchema": {"type": "object", "properties": {}}}]}))

    async def go():
        params = StdioServerParameters(command=sys.executable, args=[str(AB / "placebo_server.py"), "--specs",
                                                                     str(specs)])
        async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
            await s.initialize()
            return await s.call_tool("context", {}), await s.call_tool("plain", {})

    with_schema, plain = asyncio.run(go())
    assert not with_schema.isError, with_schema.content
    first, plain_first = with_schema.content[0], plain.content[0]
    assert isinstance(first, TextContent) and first.text == "Symbol not found in the graph."
    assert with_schema.structuredContent == {"result": "Symbol not found in the graph."}
    assert not plain.isError and plain.structuredContent is None
    assert isinstance(plain_first, TextContent) and plain_first.text == "No results."


def test_arm_g_runs_the_grep_hook_from_setup(tmp_path):
    """Arm G end to end on a tiny repo: graph build, hook index, `code-intel setup --grep-hook --no-mcp`, and the
    fake agent runs the hook on its Grep: hook log + hook_response event, no MCP server, nothing for arm A."""
    repo = tmp_path / "shop"
    (repo / "src" / "shop").mkdir(parents=True)
    (repo / "src" / "shop" / "cart.py").write_text(
        "class Cart:\n    def total(self):\n        return self.subtotal()\n\n    def subtotal(self):\n        return 0\n")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "FAKE_ANSWER": '["src/shop/cart.py:Cart.total"]',
           "FAKE_GREP_CONTENT": "src/shop/cart.py:3:        return self.subtotal()\n"}
    for cmd in (["git", "init", "-q", str(repo)], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo if cmd[1] != "init" else None, check=True, env=env)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, env=env, capture_output=True,
                         text=True).stdout.strip()
    fx = tmp_path / "fixtures.yaml"
    fx.write_text(yaml.safe_dump({"shop": {"url": str(repo), "sha": sha, "describe": "a tiny shop library"}}))
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "t.yaml").write_text(yaml.safe_dump({
        "id": "shop-who-calls", "repo": "shop", "class": "who-calls", "question": "Who calls Cart.subtotal?",
        "truth": {"items": ["src/shop/cart.py:Cart.total"], "source": "hand", "evidence": ["x"]}}))
    out = tmp_path / "out"
    cmd = [sys.executable, str(AB / "run.py"), "--tasks", str(tmp_path / "tasks" / "*.yaml"), "--fixtures", str(fx),
           "--arms", "A,G", "--seeds", "1", "--out", str(out), "--cache", str(tmp_path / "cache"),
           "--claude-bin", str(AB / "testdata" / "fake_claude.py")]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600, check=False)
    assert r.returncode == 0, r.stderr[-2000:] + r.stdout[-2000:]
    assert "[prep] grep-hook index" in r.stdout
    rows = {x["arm"]: x for x in map(json.loads, (out / "results.jsonl").read_text().splitlines())}
    g, a = rows["G"], rows["A"]
    assert not g.get("harness_error"), g.get("harness_error")
    assert g["hook_calls"] == 1 and g["hook_annotated"] == 1 and g["hook_failures"] == 0
    assert g["hook_events"] == {"PostToolUse": 1} and g["hook_errors"] == 0
    assert g["hook_ctx_chars"] > 0 and not g["used_ci"] and g["mcp_status"] == {}
    raw = (out / "raw" / "shop-who-calls__G__s1.jsonl").read_text()
    assert "Cart.total -> calls Cart.subtotal" in raw  # the hook resolved the self. call through the graph
    assert "hook_calls" not in a and not a.get("hook_events")


def test_hook_problem_flags_a_g_run_whose_hook_never_ran():
    row = {"has_init": True, "tool_calls": {"Grep": 2}, "hook_events": {}, "hook_calls": 0}
    assert "never ran" in run.hook_problem("G", row)
    assert run.hook_problem("A", row) == ""
    assert run.hook_problem("G", {**row, "hook_events": {"PostToolUse": 2}}) == ""
    assert run.hook_problem("G", {**row, "tool_calls": {"Read": 1}}) == ""


def test_report_grep_hook_section():
    rows = []
    for i in range(3):
        for arm in ("A", "G"):
            g = arm == "G"
            rows.append({"task_id": f"t{i}", "class": "who-calls", "arm": arm, "seed": 1, "model": "m",
                         "ci_version": "v", "f1": 0.9 if g else 0.6, "answer_ok": True,
                         "tokens": {"total_in": 1000, "output": 10}, "num_turns": 3, "first_turn_in": 100,
                         "n_requests": 2, "used_ci": False, "n_ci_calls": 0, "ci_sequence": [],
                         "tool_calls": {"Grep": 2}, **({"hook_calls": 2, "hook_annotated": 1, "hook_chars": 800,
                                                       "hook_ms_p50": 3.0, "hook_ms_max": 9.0} if g else {})})
    md, data = report.build(rows)
    assert "## Grep hook (arm G" in md and "Fired on 6 of 6 Grep calls over 3 runs" in md
    assert data["grep_hook"]["chars_per_run_mean"] == pytest.approx(800.0)
    assert data["deltas"]["G-A"]["f1"]["mean"] == pytest.approx(0.3)


def test_diagnose_misses_names_the_nested_def_gap(tmp_path):
    """The miss diagnosis behind the S impact loss (full2-ts): code-intel credited a call inside a nested def to the
    outer def, the agent copied it, and both the FN (nested) and the FP (outer) must be blamed on the graph. A run
    with no code-intel call must never blame the graph."""
    import diagnose_misses as dm  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "m.py").write_text(
        "def target():\n    return 1\n\n"
        "def outer():\n    def inner():\n        return target()\n    return inner\n\n"
        "def direct():\n    return target()\n")
    idx = dm.RepoIndex(tmp_path)
    files = run.repo_files(tmp_path)
    reply = ("## WILL BREAK (2)\n- outer [pkg/m.py:4] (depth: 1, path_confidence: 1.00)\n"
             "- direct [pkg/m.py:9] (depth: 1, path_confidence: 1.00)\n")
    raw = tmp_path / "raw.jsonl"
    events = [
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": run.MCP_PREFIX + "impact", "input": {"symbol": "target"}}]}},
        # a tool with an outputSchema reaches the agent JSON-wrapped; the parser must read the markdown inside
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": json.dumps({"result": reply})}]}},
    ]
    raw.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    task = {"id": "t", "class": "impact", "scoring": {"metric": "f1_at_k", "k": 10},
            "truth": {"items": ["pkg/m.py:outer.inner", "pkg/m.py:direct"]}}
    answer = ["pkg/m.py:outer", "pkg/m.py:direct"]
    row = {"task_id": "t", "arm": "S", "seed": 1, "f1": 0.5, "answer": answer,
           "score": score_items(answer, task["truth"]["items"], files, k=10)}
    d = dm.diagnose(row, task, idx, files, raw)
    assert d["fn"] == [("pkg/m.py:outer.inner", "graph: nested def -> outer (outer)")]
    assert d["fp"] == [("pkg/m.py:outer", "graph: nested def -> outer (for outer.inner)")]
    assert d["stopped_early"]  # it answered from the reply and never grepped to check

    raw.write_text("")  # the same answer with no code-intel call: the agent's miss, not the graph's
    d = dm.diagnose(row, task, idx, files, raw)
    assert d["fn"] == [("pkg/m.py:outer.inner", "agent: missed (no code-intel call)")]
    assert d["fp"] == [("pkg/m.py:outer", "agent: added")] and not d["stopped_early"]


def test_ci_python_resyncs_a_venv_older_than_its_lockfile(tmp_path, monkeypatch):
    """A venv synced before a dependency landed (pyarrow, for the bulk copy into Kuzu) failed every graph build. The
    harness re-syncs when uv.lock changed since its last sync, and only then."""
    root = tmp_path / "ci"
    (root / ".venv" / "bin").mkdir(parents=True)
    (root / ".venv" / "bin" / "python").write_text("")
    (root / "uv.lock").write_text("version = 1\n")
    calls = []
    monkeypatch.setattr(run.subprocess, "run", lambda argv, **kw: calls.append((argv, kw.get("cwd"))))
    assert run.ci_python(root, None) == str(root / ".venv" / "bin" / "python")
    assert len(calls) == 1 and "--frozen" in calls[0][0] and "--inexact" in calls[0][0] and calls[0][1] == root
    run.ci_python(root, None)  # same lockfile: no sync
    assert len(calls) == 1
    (root / "uv.lock").write_text("version = 1\n# pyarrow added\n")
    run.ci_python(root, None)
    assert len(calls) == 2
    assert run.ci_python(root, "/explicit/python") == "/explicit/python" and len(calls) == 2
