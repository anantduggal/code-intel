"""Tests for the agent A/B harness (eval/agent_ab): scorer, transcript parser, report, task files, and one
end-to-end batch through run.py with a fake claude binary on a tiny shop-domain repo (arm A: no code-intel)."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from collections import Counter
from pathlib import Path

import pytest
import yaml

from code_intel.agent.setup import rules_block
from code_intel.review.price import load_prices
from code_intel.tests.hermetic_git import GIT_SETTINGS

pytestmark = pytest.mark.measuring

ROOT = Path(__file__).resolve().parents[2]
AB = ROOT / "eval" / "agent_ab"
sys.path.insert(0, str(AB))

import codex_agent  # noqa: E402  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)
import report  # noqa: E402
import run  # noqa: E402
from score import extract_answer, loc_metrics, parse_item, score_items  # noqa: E402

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


def test_parse_item_reads_rust_go_and_java_member_syntax():
    """Impact tasks in Rust, Go and Java: an agent writes members the way its language does; all reach `Type.member`.
    `mod.rs:Searcher::search_path` used to parse with the path `mod.rs:Searcher`."""
    cases = {
        "src/searcher/mod.rs:Searcher::search_path": "src/searcher/mod.rs:Searcher.search_path",
        "src/searcher/mod.rs::Searcher::search_path": "src/searcher/mod.rs:Searcher.search_path",
        "src/lib.rs:<impl Sink for Bar>::matched": "src/lib.rs:Bar.matched",
        "src/lib.rs:<StandardSink as Sink>.matched": "src/lib.rs:StandardSink.matched",  # code-intel's own spelling
        "src/lib.rs:<Frame as fmt::Display>::fmt": "src/lib.rs:Frame.fmt",
        "src/lib.rs:<impl<T> io::Write for Buf<T>>::flush": "src/lib.rs:Buf.flush",
        "tree.go:(*node).findRoute": "tree.go:node.findRoute",
        "mux.go:(*Mux[T]).Get": "mux.go:Mux.Get",
        "src/Main.java:Parser#parse": "src/Main.java:Parser.parse",
        "src/shop/cart.py:42:Cart.total": "src/shop/cart.py:Cart.total",
    }
    for raw, key in cases.items():
        assert parse_item(raw).key() == key, raw
    assert score_items(["tree.go:(*node).findRoute"], ["tree.go:node.findRoute"])["strict"]["f1"] == 1.0


def test_score_strict_vs_lenient_and_one_to_one():
    truth = ["src/shop/cart.py:Cart.total", "src/shop/checkout.py:checkout", "src/shop/cart.py:Cart.add"]
    pred = ["src/shop/cart.py:total", "src/shop/checkout.py:checkout", "src/shop/checkout.py:checkout", "src/shop/cart.py:Cart.remove"]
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


@pytest.mark.parametrize(
    ("pred", "hit", "loc_hit"),
    [
        ("Counter.java:Counter.add(int)", False, False),  # another overload (codex-sota's A11 probe: was a hit)
        ("Counter.java:Counter.add(String s)", True, True),
        ("Counter.java:Counter#add(final java.lang.String s)", True, True),
        ("Counter.java:Counter.add", False, False),  # the gold names an overload: a bare name is not that overload
        ("Counter.java:add(String)", True, False),  # a bare name, same overload: lenient F1 only, never func@k
    ],
)
def test_an_overload_named_by_the_gold_must_be_named_by_the_answer(pred, hit, loc_hit):
    s = score_items([pred], ["Counter.java:Counter.add(String)"], None, loc_k=10)
    assert (s["lenient"]["tp"] == 1) is hit and (s["loc"]["func@1"] == 1.0) is loc_hit


def test_func_at_k_is_strict_so_a_class_never_counts_for_its_constructor():
    """ci-repos-code's a1c4804 audit: arm R ranked the class `Font.java:Font` first and the constructor ninth; the
    bare name earned func@5 for the constructor. The A11R-2 registry reads predictions never more leniently."""
    gold = ["src/main/java/org/x/Font.java:Font.Font"]
    preds = ["src/main/java/org/x/Font.java:Font", *[f"src/main/java/org/x/A{i}.java:A{i}.a" for i in range(7)], *gold]
    s = score_items(preds, gold, None, loc_k=10)
    assert s["lenient"]["tp"] == 1 and s["loc"]["func@5"] == 0.0 and s["loc"]["func@10"] == 1.0
    assert s["loc"]["mrr"] == round(1 / 9, 4) and s["loc"]["recall@10"] == 1.0


def test_parameter_types_are_compared_the_same_way_whoever_wrote_them():
    a = parse_item("a/C.java:C.put(java.util.Map<java.lang.String, Integer> m, @Nullable int[] xs)")
    b = parse_item("a/C.java:C.put(Map<String,Integer>, int[])")
    assert a == b and a.sig == "Map<String,Integer>,int[]"
    assert parse_item("w.ts:Store.get(key: string)").sig == "string"
    # a gold without parameter types (no overloads: Python, Go, Rust) matches on the name, whatever the answer adds
    assert score_items(["src/shop/cart.py:Cart.total(self)"], ["src/shop/cart.py:Cart.total"], FILES)["lenient"]["tp"] == 1


def test_a_change_no_function_owns_is_not_a_function_hit():
    """codex-sota's A11 probe: empty function truth scored func@1 = 1 for any answer. It is now not applicable."""
    s = score_items(["src/shop/cart.py:Cart.total"], [], FILES, loc_k=10, gold_files=["src/shop/cart.py"])
    assert all(s["loc"][k] is None for k in ("func@1", "func@5", "func@10", "all_gold", "mrr", "recall@10"))
    assert s["loc"]["file@1"] == 1.0 and s["loc"]["file_recall"] == 1.0
    assert score_items([], [], FILES, loc_k=10)["loc"]["file@1"] is None  # no gold file either: nothing to score
    # gold files beyond the functions' own: a file-only change still counts at the file level
    both = score_items(
        ["src/shop/cart.py:Cart.total"],
        ["src/shop/cart.py:Cart.total"],
        FILES,
        loc_k=10,
        gold_files=["src/shop/cart.py", "src/shop/setup.cfg"],
    )
    assert both["loc"]["func@1"] == 1.0 and both["loc"]["file@5"] == 0.0


def test_report_leaves_not_applicable_metrics_out_of_means_and_pairs():
    import report  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    assert report.known_mean([1.0, None, 0.0]) == 0.5 and math.isnan(report.known_mean([None]))
    assert math.isnan(report.known_mean([1.0, float("nan")]))  # an unknown cost still spoils its mean
    rows = [
        {"task_id": t, "arm": a, "seed": 1, "loc": {"func@1": v}}
        for t, a, v in (("t1", "A", 0.0), ("t1", "S", 1.0), ("t2", "A", None), ("t2", "S", None))
    ]
    per = report._loc_task_means(rows)
    assert report._pair_diffs(per["S"], per["A"], "func@1") == [1.0]  # t2 has no gold function: not paired
    assert report._loc_means([r for r in rows if r["arm"] == "S"])["func@1"] == 1.0


def test_extract_answer_takes_the_last_json_block():
    text = 'first ```json\n{"answer": ["a.py:x"]}\n``` then\n```json\n{"answer": ["b.py:y", "c.py:z"]}\n```'
    assert extract_answer(text) == (["b.py:y", "c.py:z"], "fenced")
    assert extract_answer('the answer is ["a.py:x"]')[0] == ["a.py:x"]
    assert extract_answer("no json here")[0] is None


def test_parse_stream_counts_tokens_turns_and_code_intel_calls():
    lines = [
        json.dumps(
            {
                "type": "system",
                "subtype": "init",
                "tools": ["Read", "mcp__codeintel__impact"],
                "mcp_servers": [{"name": "codeintel", "status": "connected"}],
                "model": "m",
            }
        ),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "1",
                    "usage": {"input_tokens": 3, "output_tokens": 4},
                    "content": [{"type": "tool_use", "name": "mcp__codeintel__impact"}, {"type": "tool_use", "name": "Grep"}],
                },
            }
        ),
        json.dumps(
            {
                "type": "result",
                "subtype": "success",
                "num_turns": 3,
                "total_cost_usd": 0.5,
                "result": "ok",
                "usage": {"input_tokens": 10, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30, "output_tokens": 40},
            }
        ),
    ]
    p = run.parse_stream(lines)
    assert p["tokens"] == {"input": 10, "cache_creation": 20, "cache_read": 30, "output": 40, "total_in": 60, "total": 100}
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
        # never code-intel itself (circular): A11's tasks take their truth from the public PR's gold patch
        assert t["truth"]["source"] in {"hand", "labels", "oracle", "swe-bench-gold-patch", "gold-patch"}
        assert t["truth"].get("evidence"), t["id"]
        for item in t["truth"]["items"]:
            assert parse_item(item) is not None, (t["id"], item)
    assert sum(1 for t in tasks if t.get("smoke")) == 5


def test_end_to_end_batch_with_fake_claude(tmp_path):
    """run.py on a tiny local git repo, arm A, 2 seeds, with a fake claude; then report.py."""
    repo = tmp_path / "shop"
    (repo / "src" / "shop").mkdir(parents=True)
    (repo / "src" / "shop" / "cart.py").write_text("class Cart:\n    def total(self):\n        return 0\n")
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": GIT_SETTINGS,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    subprocess.run(["git", "init", "-q", str(repo)], check=True, env=env)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True, env=env)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, env=env, capture_output=True, text=True).stdout.strip()
    fx = tmp_path / "fixtures.yaml"
    # `dir`: a per-commit fixture still runs in a folder named like the project
    fx.write_text(yaml.safe_dump({"shop": {"url": str(repo), "sha": sha, "describe": "a tiny shop library", "dir": "shopdir"}}))
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "t.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "shop-who-calls",
                "repo": "shop",
                "class": "who-calls",
                "question": "Who calls Cart.total?",
                "truth": {"items": ["src/shop/cart.py:Cart.total"], "source": "hand", "evidence": ["x"]},
            }
        )
    )
    out = tmp_path / "out"
    cmd = [
        sys.executable,
        str(AB / "run.py"),
        "--tasks",
        str(tmp_path / "tasks" / "*.yaml"),
        "--fixtures",
        str(fx),
        "--arms",
        "A",
        "--seeds",
        "2",
        "--out",
        str(out),
        "--cache",
        str(tmp_path / "cache"),
        "--claude-bin",
        str(AB / "testdata" / "fake_claude.py"),
    ]
    cwd_log, env_log = tmp_path / "cwd.log", tmp_path / "env.log"
    r = subprocess.run(cmd, env={**env, "FAKE_CWD_LOG": str(cwd_log), "FAKE_ENV_LOG": str(env_log)}, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr + r.stdout
    assert [Path(x).name for x in cwd_log.read_text().split()] == ["shopdir", "shopdir"]
    seen = [json.loads(x) for x in env_log.read_text().splitlines()]  # arm A: no rules file, no memory, git stops
    assert all(
        e["CLAUDE_CODE_DISABLE_CLAUDE_MDS"] == e["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == e["CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS"] == "1"
        for e in seen
    )
    assert [Path(e["GIT_CEILING_DIRECTORIES"]) for e in seen] == [Path(x).resolve().parent for x in cwd_log.read_text().split()]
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
            rows.append(
                {
                    "task_id": f"t{i}",
                    "class": "who-calls" if i < 3 else "impact",
                    "arm": arm,
                    "seed": 1,
                    "model": "m",
                    "ci_version": "v",
                    "f1": f1,
                    "answer_ok": True,
                    "tokens": {"total_in": tok, "output": 10},
                    "num_turns": 3,
                    "used_ci": arm == "B",
                    "n_ci_calls": 1 if arm == "B" else 0,
                    "ci_sequence": ["impact"] if arm == "B" else [],
                }
            )
    md, data = report.build(rows)
    d = data["deltas"]["B-A"]
    assert d["f1"]["mean"] == pytest.approx(0.2) and d["f1"]["ci95"][0] == pytest.approx(0.2)
    assert d["tok_in"]["rel_pct"] == pytest.approx(-40.0)
    assert d["f1_wtl"] == [6, 0, 0]
    assert data["arms"]["B"]["adoption_pct"] == 100.0


def test_f1_at_k_scores_only_the_first_k_ranked_items():
    truth = [f"src/shop/cart.py:f{i}" for i in range(6)]
    pred = [
        "src/shop/cart.py:f0",
        "src/shop/cart.py:f1",
        "src/shop/cart.py:x",
        "src/shop/cart.py:f2",
        "src/shop/cart.py:y",
        "src/shop/cart.py:z",
    ]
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
    lines = [
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": m,
                    "usage": {"input_tokens": 2, "cache_creation_input_tokens": c, "cache_read_input_tokens": r},
                    "content": [],
                },
            }
        )
        for m, c, r in (("a", 100, 900), ("a", 100, 900), ("b", 50, 1000))
    ]
    p = run.parse_stream(lines)
    assert p["first_turn_in"] == 1002 and p["n_requests"] == 2 and p["per_request_in"] == [1002, 1052]


def test_check_tasks_catches_bad_evidence(tmp_path):
    import check_tasks

    (tmp_path / "src" / "shop").mkdir(parents=True)
    (tmp_path / "src" / "shop" / "cart.py").write_text(
        "class Cart:\n    def total(self):\n        return self.subtotal()\n\n    def subtotal(self):\n        return 0\n"
    )
    good = {
        "id": "t",
        "class": "who-calls",
        "question": "Who calls subtotal?",
        "truth": {"items": ["src/shop/cart.py:Cart.total"], "evidence": ["src/shop/cart.py:3 return self.subtotal() (Cart.total)"]},
    }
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
    subject's own (old) code_intel/ and every B/C run there had no server.

    The server comes from the tree under test, an absolute path first on PYTHONPATH, as an installed code-intel would
    be. Otherwise the result depends on the test's environment: a venv without code-intel installed finds no server,
    one whose code-intel is another checkout tests that checkout, and a relative entry such as "." resolves in the
    subject checkout and imports the subject's package even with -P."""
    (tmp_path / "code_intel").mkdir()
    (tmp_path / "code_intel" / "__init__.py").write_text('raise SystemExit("shadowed by the subject repo")\n')
    args = run.mcp_config("B", sys.executable, Path("/x/graph.db"))["mcpServers"]["codeintel"]["args"]
    assert args[:3] == ["-P", "-m", "code_intel.mcp.server"]
    env = os.environ | {"PYTHONPATH": os.pathsep.join([str(ROOT), *filter(None, [os.environ.get("PYTHONPATH")])])}
    r = subprocess.run([sys.executable, *args[:3], "--help"], cwd=tmp_path, capture_output=True, text=True, env=env)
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
            assert t["arms"] == ["B", "C", "P", "S", "DS"] and f"mcp__codeintel__{t['sanity_tool']}" in t["question"]
            assert f"tool `{t['sanity_tool']}` (server `codeintel`" in t["question"]  # Codex's name for it too


def test_sanity_gate_judges_each_arm_on_its_own_tasks():
    import sanity_check  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    grep = {"sanity_tool": "Grep", "seed": 1, "task_id": "t"}
    mcp = {"sanity_tool": "context", "seed": 1, "task_id": "t"}
    assert sanity_check.verdict({**grep, "arm": "G", "tool_calls": {"Grep": 1}, "hook_events": {"PostToolUse": 1}}) == ""
    assert "did not fire" in sanity_check.verdict({**grep, "arm": "G", "tool_calls": {"Grep": 1}})
    assert "control" in sanity_check.verdict({**grep, "arm": "A", "hook_events": {"PostToolUse": 1}})
    assert sanity_check.verdict({**grep, "arm": "A"}) == ""
    assert sanity_check.verdict({**grep, "arm": "B"}) is None and sanity_check.verdict({**mcp, "arm": "G"}) is None
    assert "failed" in sanity_check.verdict({**mcp, "arm": "P", "used_ci": True, "ci_errors": 1})
    # an answer that is itself an error (a guessed name: "No symbol named X") is listed, not failed
    assert sanity_check.verdict({**mcp, "arm": "DS", "used_ci": True, "ci_errors": 0, "ci_error_answers": 1}) == ""


def _rules_sha() -> str:
    """Of the block that `code-intel setup` writes."""
    return run.rules_info(run.marked_block(rules_block(), run.RULES_MARKS))["setup_rules_sha"]


def test_arm_s_runs_code_intel_setup_in_the_work_dir(tmp_path):
    """Arm S end to end on a tiny repo: graph build, preflight, `code-intel setup`, the fake agent sees its .mcp.json."""
    repo = tmp_path / "shop"
    (repo / "src" / "shop").mkdir(parents=True)
    (repo / "src" / "shop" / "cart.py").write_text(
        "class Cart:\n    def total(self):\n        return self.subtotal()\n\n    def subtotal(self):\n        return 0\n"
    )
    # The server starts in the fixture checkout. Use this tree and pytest's
    # interpreter even when the environment is shared and has no editable install.
    env = {
        **os.environ,
        "PYTHONPATH": str(ROOT),
        "GIT_CONFIG_GLOBAL": GIT_SETTINGS,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "FAKE_ANSWER": '["src/shop/cart.py:Cart.total"]',
    }
    for cmd in (["git", "init", "-q", str(repo)], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo if cmd[1] != "init" else None, check=True, env=env)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, env=env, capture_output=True, text=True).stdout.strip()
    fx = tmp_path / "fixtures.yaml"
    fx.write_text(yaml.safe_dump({"shop": {"url": str(repo), "sha": sha, "describe": "a tiny shop library"}}))
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "t.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "shop-who-calls",
                "repo": "shop",
                "class": "who-calls",
                "question": "Who calls Cart.subtotal?",
                "truth": {"items": ["src/shop/cart.py:Cart.total"], "source": "hand", "evidence": ["x"]},
            }
        )
    )
    out = tmp_path / "out"
    cmd = [
        sys.executable,
        str(AB / "run.py"),
        "--tasks",
        str(tmp_path / "tasks" / "*.yaml"),
        "--fixtures",
        str(fx),
        "--arms",
        "A,S",
        "--ci-python",
        sys.executable,
        "--seeds",
        "1",
        "--out",
        str(out),
        "--cache",
        str(tmp_path / "cache"),
        "--claude-bin",
        str(AB / "testdata" / "fake_claude.py"),
    ]
    r = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:] + r.stdout[-2000:]
    assert "[preflight] shop: MCP server answers initialize" in r.stdout
    rows = {x["arm"]: x for x in map(json.loads, (out / "results.jsonl").read_text().splitlines())}
    s = rows["S"]
    assert not s.get("harness_error"), s.get("harness_error")
    assert s["used_ci"] and s["mcp_status"] == {"codeintel": "connected"} and s["f1"] == 1.0
    assert s["setup_rules_sha"] == _rules_sha() and "created   CLAUDE.md" in s["setup_output"]
    assert not rows["A"]["used_ci"]


def test_report_setup_section_pairs_s_against_b():
    rows = []
    for i in range(4):
        for arm, used, first, f1 in (("A", False, 100, 0.5), ("B", False, 200, 0.5), ("S", True, 900, 0.8)):
            rows.append(
                {
                    "task_id": f"t{i}",
                    "class": "impact",
                    "arm": arm,
                    "seed": 1,
                    "model": "m",
                    "ci_version": "v",
                    "f1": f1,
                    "answer_ok": True,
                    "tokens": {"total_in": 1000, "output": 10},
                    "num_turns": 3,
                    "first_turn_in": first,
                    "n_requests": 2,
                    "used_ci": used,
                    "n_ci_calls": int(used),
                    "ci_sequence": ["impact"] if used else [],
                }
            )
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
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "1",
                    "usage": {},
                    "content": [
                        {"type": "tool_use", "id": "t1", "name": "mcp__codeintel__impact"},
                        {"type": "tool_use", "id": "t2", "name": "Grep"},
                    ],
                },
            }
        ),
        json.dumps(
            {
                "type": "user",
                "message": {
                    "content": [
                        {"type": "tool_result", "tool_use_id": "t1", "is_error": True},
                        {"type": "tool_result", "tool_use_id": "t2", "is_error": True},
                    ]
                },
            }
        ),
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

    out_schema = {
        "properties": {"result": {"title": "Result", "type": "string"}},
        "required": ["result"],
        "title": "contextOutput",
        "type": "object",
    }
    specs = tmp_path / "specs.json"
    specs.write_text(
        json.dumps(
            {
                "server_name": "code-intel",
                "tools": [
                    {
                        "name": "context",
                        "description": "d",
                        "inputSchema": {"type": "object", "properties": {}},
                        "outputSchema": out_schema,
                    },
                    {"name": "plain", "description": "d", "inputSchema": {"type": "object", "properties": {}}},
                ],
            }
        )
    )

    async def go():
        params = StdioServerParameters(command=sys.executable, args=[str(AB / "placebo_server.py"), "--specs", str(specs)])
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
        "class Cart:\n    def total(self):\n        return self.subtotal()\n\n    def subtotal(self):\n        return 0\n"
    )
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": GIT_SETTINGS,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "FAKE_ANSWER": '["src/shop/cart.py:Cart.total"]',
        "FAKE_GREP_CONTENT": "src/shop/cart.py:3:        return self.subtotal()\n",
    }
    for cmd in (["git", "init", "-q", str(repo)], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo if cmd[1] != "init" else None, check=True, env=env)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, env=env, capture_output=True, text=True).stdout.strip()
    fx = tmp_path / "fixtures.yaml"
    fx.write_text(yaml.safe_dump({"shop": {"url": str(repo), "sha": sha, "describe": "a tiny shop library"}}))
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "t.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "shop-who-calls",
                "repo": "shop",
                "class": "who-calls",
                "question": "Who calls Cart.subtotal?",
                "truth": {"items": ["src/shop/cart.py:Cart.total"], "source": "hand", "evidence": ["x"]},
            }
        )
    )
    out = tmp_path / "out"
    cmd = [
        sys.executable,
        str(AB / "run.py"),
        "--tasks",
        str(tmp_path / "tasks" / "*.yaml"),
        "--fixtures",
        str(fx),
        "--arms",
        "A,G",
        "--seeds",
        "1",
        "--out",
        str(out),
        "--cache",
        str(tmp_path / "cache"),
        "--claude-bin",
        str(AB / "testdata" / "fake_claude.py"),
    ]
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
            rows.append(
                {
                    "task_id": f"t{i}",
                    "class": "who-calls",
                    "arm": arm,
                    "seed": 1,
                    "model": "m",
                    "ci_version": "v",
                    "f1": 0.9 if g else 0.6,
                    "answer_ok": True,
                    "tokens": {"total_in": 1000, "output": 10},
                    "num_turns": 3,
                    "first_turn_in": 100,
                    "n_requests": 2,
                    "used_ci": False,
                    "n_ci_calls": 0,
                    "ci_sequence": [],
                    "tool_calls": {"Grep": 2},
                    **({"hook_calls": 2, "hook_annotated": 1, "hook_chars": 800, "hook_ms_p50": 3.0, "hook_ms_max": 9.0} if g else {}),
                }
            )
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
        "def direct():\n    return target()\n"
    )
    idx = dm.RepoIndex(tmp_path)
    files = run.repo_files(tmp_path)
    reply = (
        "## WILL BREAK (2)\n- outer [pkg/m.py:4] (depth: 1, path_confidence: 1.00)\n"
        "- direct [pkg/m.py:9] (depth: 1, path_confidence: 1.00)\n"
    )
    raw = tmp_path / "raw.jsonl"
    events = [
        {
            "type": "assistant",
            "message": {"content": [{"type": "tool_use", "id": "t1", "name": run.MCP_PREFIX + "impact", "input": {"symbol": "target"}}]},
        },
        # a tool with an outputSchema reaches the agent JSON-wrapped; the parser must read the markdown inside
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t1", "content": json.dumps({"result": reply})}]}},
    ]
    raw.write_text("\n".join(json.dumps(e) for e in events) + "\n")
    task = {
        "id": "t",
        "class": "impact",
        "scoring": {"metric": "f1_at_k", "k": 10},
        "truth": {"items": ["pkg/m.py:outer.inner", "pkg/m.py:direct"]},
    }
    answer = ["pkg/m.py:outer", "pkg/m.py:direct"]
    row = {
        "task_id": "t",
        "arm": "S",
        "seed": 1,
        "f1": 0.5,
        "answer": answer,
        "score": score_items(answer, task["truth"]["items"], files, k=10),
    }
    d = dm.diagnose(row, task, idx, files, raw)
    assert d["fn"] == [("pkg/m.py:outer.inner", "graph: nested def -> outer (outer)")]
    assert d["fp"] == [("pkg/m.py:outer", "graph: nested def -> outer (for outer.inner)")]
    assert d["stopped_early"]  # it answered from the reply and never grepped to check

    raw.write_text("")  # the same answer with no code-intel call: the agent's miss, not the graph's
    d = dm.diagnose(row, task, idx, files, raw)
    assert d["fn"] == [("pkg/m.py:outer.inner", "agent: missed (no code-intel call)")]
    assert d["fp"] == [("pkg/m.py:outer", "agent: added")] and not d["stopped_early"]


def test_the_checkout_the_harness_runs_from_is_never_synced(monkeypatch):
    """CI's Python 3.11 job: tests started the harness with arms that serve code-intel and no --ci-python, and its
    `uv sync --python 3.12` in the repo root swapped the suite's own venv mid-run. That checkout now serves with the
    running interpreter, and nothing is synced or written there."""
    calls = []
    monkeypatch.setattr(run.subprocess, "run", lambda argv, **kw: calls.append(argv))
    assert run.ci_python(run.REPO_ROOT, None) == sys.executable and calls == []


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


SWE_SRC = """\
import os


class Cart:
    def total(self):
        def fmt(x):
            return str(x)
        return fmt(1)

    def add(self, item):
        self.items.append(item)
        return self


def helper():
    return 1
"""
# rewrites a line of a def nested in Cart.total; inserts inside Cart.add; appends a NEW function after helper's last
# line ("-16,0": insert after old line 16), which edits no existing function
SWE_PATCH = """\
diff --git a/src/shop/cart.py b/src/shop/cart.py
--- a/src/shop/cart.py
+++ b/src/shop/cart.py
@@ -6,3 +6,3 @@ class Cart:
         def fmt(x):
-            return str(x)
+            return f"{x:.2f}"
         return fmt(1)
@@ -11,2 +11,3 @@ class Cart:
         self.items.append(item)
+        self.count += 1
         return self
@@ -16,0 +17,4 @@ def helper():
+
+
+def added():
+    return 2
"""


def test_swe_loc_derives_the_edited_functions_from_the_gold_patch(tmp_path):
    """Truth for the SWE-bench localization tasks is the published edit_functions; swe_loc re-derives it from the gold
    patch so each item gets an evidence line check_tasks can verify. Nested defs count as their method; a function
    the patch ADDS is not an edited one, even when it is appended right after an existing function's last line."""
    import check_tasks  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)
    import swe_loc  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    (tmp_path / "src" / "shop").mkdir(parents=True)
    (tmp_path / "src" / "shop" / "cart.py").write_text(SWE_SRC)
    assert swe_loc.changed_old_lines(SWE_PATCH)["src/shop/cart.py"][-1] == (16, "+", "    return 2")
    items, evidence = swe_loc.derive(SWE_PATCH, tmp_path)
    assert items == ["src/shop/cart.py:Cart.add", "src/shop/cart.py:Cart.total"]
    assert evidence["src/shop/cart.py:Cart.total"].startswith("src/shop/cart.py:7 return str(x) (Cart.total: a line")
    assert evidence["src/shop/cart.py:Cart.add"].startswith("src/shop/cart.py:11 self.items.append(item) (Cart.add")
    task = {
        "id": "t",
        "repo": "shop",
        "class": "localization",
        "question": "Totals print without decimals.",
        "truth": {"items": items, "source": "swe-bench-gold-patch", "evidence": [evidence[i] for i in items]},
    }
    errs, _ = check_tasks.check(task, tmp_path)
    assert errs == []


def test_swe_loc_writes_tasks_and_one_fixture_per_base_commit(tmp_path):
    pa = pytest.importorskip("pyarrow")
    import pyarrow.parquet as pq

    sha = "0123456789abcdef0123456789abcdef01234567"
    src = tmp_path / "src" / "shop-0123456@0123456"
    (src / "src" / "shop").mkdir(parents=True)
    (src / "src" / "shop" / "cart.py").write_text(SWE_SRC)
    row = {
        "repo": "acme/shop",
        "instance_id": "acme__shop-7",
        "base_commit": sha,
        "patch": SWE_PATCH,
        "problem_statement": "Totals print without decimals.\n\tSee cart.py   \n",
        "created_at": "2021-07-07T00:00:00Z",
        "edit_functions": ["src/shop/cart.py:Cart.total", "src/shop/cart.py:Cart.add"],
    }
    bad = {**row, "instance_id": "acme__shop-8", "edit_functions": ["src/shop/cart.py:helper"]}
    pq.write_table(pa.Table.from_pylist([row, bad]), tmp_path / "lite.parquet")
    fx = tmp_path / "fixtures.yaml"
    fx.write_text("shop:\n  url: https://example.com/shop\n  sha: " + sha + "\n  describe: shop\n")
    (tmp_path / "tasks").mkdir()
    cmd = [
        sys.executable,
        str(AB / "swe_loc.py"),
        "--parquet",
        str(tmp_path / "lite.parquet"),
        "--src-dir",
        str(tmp_path / "src"),
        "--out",
        str(tmp_path / "tasks"),
        "--fixtures",
        str(fx),
        "--split",
        "dev",
    ]
    r = subprocess.run([*cmd, "--ids", "acme__shop-7"], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    t = run.load_tasks([str(tmp_path / "tasks" / "*.yaml")])[0]
    assert (t["id"], t["repo"], t["split"], t["truth"]["source"]) == ("shop-swe-7", "shop-0123456", "dev", "swe-bench-gold-patch")
    assert t["question"].endswith("Totals print without decimals.\n    See cart.py")  # whitespace only normalised
    assert "Issue:" in (tmp_path / "tasks" / "shop-swe-7.yaml").read_text().split("question: |")[1]  # a block
    fixtures = run.load_fixtures(str(fx))
    assert fixtures["shop-0123456"] == {
        "url": "https://github.com/acme/shop",
        "sha": sha,
        "tag": "0123456",
        "dir": "shop",
        "describe": "acme/shop at commit 0123456 (2021-07)",
    }
    assert run.task_k(t) is None and t["scoring"] == {"metric": "loc", "k": 10}  # ranked, func@k, not F1
    # ranked answer, second gold item at rank 4. Gold is capped at k (LocAgent): one of the two at rank 1 makes
    # func@1; func@5 needs both in the first 5; MRR comes from the first hit
    row = run.score_answer(t, ["src/shop/cart.py:Cart.add", "a.py:x", "b.py:y", "src/shop/cart.py:Cart.total"], None)
    assert row["metric"] == "func@10" and row["f1"] == 1.0 and row["loc"]["func@1"] == 1.0
    assert row["loc"]["func@5"] == 1.0 and row["loc"]["mrr"] == 1.0 and row["loc"]["cover_n"] == 4
    assert row["loc"]["file@1"] == 1.0 and row["loc"]["site_precision"] == 0.5
    miss = run.score_answer(t, ["b.py:y"] * 1 + [f"c{i}.py:z" for i in range(9)] + ["src/shop/cart.py:Cart.add"], None)
    assert miss["f1"] == 0.0 and miss["loc"]["mrr"] == round(1 / 11, 4) and miss["loc"]["all_gold"] == 0.0
    # an instance whose published list disagrees with the patch is refused, not written
    r = subprocess.run([*cmd, "--ids", "acme__shop-8"], capture_output=True, text=True, check=False)
    assert r.returncode == 1 and "derived" in r.stderr and not (tmp_path / "tasks" / "shop-swe-8.yaml").exists()


GO_MUX = """\
package chi

type Mux struct{}

func (mx *Mux) handle(p string) {
\tmx.route(p)
}

func (mx *Mux) route(p string) {}

func (mx *Mux) Get(p string) {
\tmx.handle(p)
}

func (mx *Mux) Post(p string) {
\tmx.handle(p)
}

func Serve(mx *Mux) {
\tmx.Get("/")
}
"""
GO_TEST = """\
package chi

func TestHandle(t *testing.T) {
\t(&Mux{}).handle("/")
}
"""


def _go_def(i, q, line, test=False, f="mux.go"):
    return {"id": i, "file": f, "qual": q, "line": line, "end_line": line + 2, "kind": "method" if "." in q else "function", "test": test}


def _go_call(a, b, line, text, f="mux.go"):
    return {"caller": a, "callee": b, "file": f, "line": line, "text": text}


def _go_callgraph():
    d, c = _go_def, _go_call
    return {
        "fixture": "chi",
        "language": "go",
        "repo_url": "https://example.com/chi",
        "sha": "0" * 40,
        "oracle": "callgraph -algo=static",
        "made_by": "callgraph ./...",
        "defs": [
            d("h", "Mux.handle", 5),
            d("r", "Mux.route", 9),
            d("g", "Mux.Get", 11),
            d("p", "Mux.Post", 15),
            d("s", "Serve", 19),
            d("t", "TestHandle", 3, True, "mux_test.go"),
        ],
        "calls": [
            c("h", "r", 6, "mx.route(p)"),
            c("g", "h", 12, "mx.handle(p)"),
            c("p", "h", 16, "mx.handle(p)"),
            c("s", "g", 20, 'mx.Get("/")'),
            c("t", "h", 4, '(&Mux{}).handle("/")', "mux_test.go"),
        ],
    }


def test_impact_tasks_follow_the_preregistered_rule_and_pass_the_checker(tmp_path):
    """Generated impact tasks: truth is the oracle's two levels of non-test callers; a test caller never counts; k
    covers the whole truth; every item has evidence check_tasks verifies in the Go source."""
    import check_tasks  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)
    import impact_tasks  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    (tmp_path / "mux.go").write_text(GO_MUX)
    (tmp_path / "mux_test.go").write_text(GO_TEST)
    picked = impact_tasks.select(_go_callgraph(), n=5)
    assert [c["target"]["qual"] for c in picked] == ["Mux.handle"]  # route: 1 caller; Get: 1; Post, Serve: none
    task = impact_tasks.to_task(_go_callgraph(), picked[0], set())
    assert task["id"] == "chi-impact2-mux-handle" and task["split"] in {"dev", "held-out"}
    assert task["truth"]["items"] == ["mux.go:Mux.Get", "mux.go:Mux.Post", "mux.go:Serve"]
    assert task["scoring"] == {"metric": "f1_at_k", "k": 10} and run.task_k(task) == 10
    assert "`Mux.handle` (defined in `mux.go`)" in task["question"] and "interface" in task["question"]
    assert check_tasks.check(task, tmp_path) == ([], [])
    bad = json.loads(json.dumps(task))
    bad["truth"]["evidence"][0] = bad["truth"]["evidence"][0].replace("(Mux.Get -> Mux.handle)", "(Mux.Get -> nope)")
    errs, _ = check_tasks.check(bad, tmp_path)
    assert any("callee 'nope' is not on mux.go:12" in e for e in errs)
    assert impact_tasks.split_of("chi-impact2-mux-handle") == task["split"]  # the split is a function of the id


def test_impact_task_ids_never_repeat():
    """chrono defines parseDuration in each locale's constants.ts: the file stem does not tell them apart, the path
    does, so no task file is written over another."""
    import impact_tasks  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    taken = {"chrono-impact2-to-hankaku"}
    ids = [
        impact_tasks.task_id("chrono", {"qual": "parseDuration", "file": f"src/locales/{loc}/constants.ts"}, taken)
        for loc in ("de", "en", "fr")
    ]
    assert ids == [
        "chrono-impact2-parse-duration",
        "chrono-impact2-parse-duration-constants",
        "chrono-impact2-parse-duration-src-locales-fr-constants",
    ]
    assert set(ids) < taken


def test_a_deeper_impact_rule_takes_three_levels_and_cites_the_level_below():
    """A three-level rule: the truth adds the callers of the second level, each cited where it calls the level below
    it; the floor on what the last level adds is a filter; the task id carries the rule's name."""
    import impact_tasks  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    cg = _go_callgraph()
    cg["defs"].append(_go_def("l", "ListenAndServe", 23))
    cg["calls"].append(_go_call("l", "s", 24, "Serve(mx)"))
    rule = impact_tasks.Rule("t3", 3, (2, 8), (3, 10), 1, 1, "t3:", "up to three levels")
    picked = impact_tasks.select(cg, n=5, rule=rule)
    assert [c["target"]["qual"] for c in picked] == ["Mux.handle"] and picked[0]["levels"] == [2, 1, 1]
    task = impact_tasks.to_task(cg, picked[0], set())
    assert task["id"] == "chi-t3-mux-handle" and "up to three levels?" in task["question"]
    assert task["truth"]["items"] == ["mux.go:Mux.Get", "mux.go:Mux.Post", "mux.go:Serve", "mux.go:ListenAndServe"]
    assert task["truth"]["evidence"][-1] == "mux.go:24 Serve(mx) (ListenAndServe -> Serve)"
    assert "1 direct" not in task["truth"]["method"] and "1 at level 3" in task["truth"]["method"]
    assert impact_tasks.select(cg, n=5, rule=rule._replace(last_min=2)) == []


def test_the_deep3_rule_keeps_its_preregistered_constants():
    """deep3 was pre-registered in the lane STATUS (2026-12-17) before any task or run: its numbers never move."""
    import impact_tasks  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    assert tuple(impact_tasks.RULES["deep3"])[:7] == ("deep3", 3, (2, 8), (15, 80), 5, 2, "impact3:")
    assert tuple(impact_tasks.RULES["impact2"])[:7] == ("impact2", 2, (2, 8), (3, 25), 0, 1, "")


def test_check_tasks_accepts_a_rust_call_through_a_use_alias(tmp_path):
    """rust-analyzer names the real callee of a call made through a `use ... as` re-export; the line shows only the
    alias. The alias counts when a `use` declaration in the subject gives it, and a cast never does."""
    import check_tasks  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "flags.rs").write_text("pub(crate) use crate::version::{\n    generate_pcre2 as pcre2_version,\n};\n")
    (tmp_path / "src" / "main.rs").write_text("fn run() {\n    let v = flags::pcre2_version();\n    let n = len as usize;\n}\n")
    task = {
        "id": "t",
        "class": "impact",
        "question": "If generate_pcre2 changed?",
        "truth": {"items": ["src/main.rs:run"], "evidence": ["src/main.rs:2 let v = flags::pcre2_version(); (run -> generate_pcre2)"]},
    }
    assert check_tasks.check(task, tmp_path) == ([], [])
    cast = json.loads(json.dumps(task))
    cast["truth"]["evidence"][0] = "src/main.rs:3 let n = len as usize; (run -> usize_len)"
    assert any("callee 'usize_len' is not on src/main.rs:3" in e for e in check_tasks.check(cast, tmp_path)[0])


def test_check_tasks_accepts_a_typescript_call_through_an_import_alias(tmp_path):
    """graphql-js imports `printForError as print`, so its calls show only `print` while the TypeScript checker names
    printForError. A named import (or re-export) gives the alias; an `as` type assertion never does, and neither does
    an installed dependency's import."""
    import check_tasks  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    (tmp_path / "src").mkdir()
    (tmp_path / "node_modules" / "dep").mkdir(parents=True)
    (tmp_path / "node_modules" / "dep" / "index.ts").write_text("import { realFn as other } from 'x';\n")
    (tmp_path / "src" / "values.ts").write_text(
        "import { printForError as print } from './printer';\n"
        "export function coerce(node) {\n  const t = raw as Wrapped;\n  Wrapped(t);\n  other(t);\n  return print(t);\n}\n"
    )
    task = {
        "id": "t",
        "class": "impact",
        "question": "If printForError changed?",
        "truth": {"items": ["src/values.ts:coerce"], "evidence": ["src/values.ts:6 return print(t); (coerce -> printForError)"]},
    }
    assert check_tasks.check(task, tmp_path) == ([], [])
    for line, code, callee in ((4, "Wrapped(t);", "raw"), (5, "other(t);", "realFn")):
        bad = json.loads(json.dumps(task))
        bad["truth"]["evidence"][0] = f"src/values.ts:{line} {code} (coerce -> {callee})"
        assert any(f"callee {callee!r} is not on src/values.ts:{line}" in e for e in check_tasks.check(bad, tmp_path)[0])


def test_check_tasks_names_a_typescript_caller_as_the_scorer_does(tmp_path):
    """A TypeScript class often lives in a file of its name, and the scorer reads `TypeInfo.ts:TypeInfo.enter` as
    `enter`: the evidence's caller `TypeInfo.enter` backs that item, and another method does not."""
    import check_tasks  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "TypeInfo.ts").write_text(
        "export class TypeInfo {\n  enter(node) {\n    return this.getInputType();\n  }\n"
        "  leave(node) {\n    return this.getInputType();\n  }\n  getInputType() {\n    return 1;\n  }\n}\n"
    )
    task = {
        "id": "t",
        "class": "impact",
        "question": "If getInputType changed?",
        "truth": {
            "items": ["src/TypeInfo.ts:TypeInfo.enter"],
            "evidence": ["src/TypeInfo.ts:3 return this.getInputType(); (TypeInfo.enter -> TypeInfo.getInputType)"],
        },
    }
    assert check_tasks.check(task, tmp_path) == ([], [])
    leave = json.loads(json.dumps(task))
    leave["truth"]["evidence"][0] = "src/TypeInfo.ts:6 return this.getInputType(); (TypeInfo.leave -> TypeInfo.getInputType)"
    assert check_tasks.check(leave, tmp_path)[0] == ["truth item without evidence: src/TypeInfo.ts:TypeInfo.enter"]


def _loc_scores(f10, f5):
    return {"func@1": 0.0, "func@5": f5, "func@10": f10, "file@1": 1.0, "file@5": 1.0, "all_gold": f10, "recall@10": f10, "mrr": 0.5}


def test_report_localization_section_pairs_func_at_10_against_a():
    loc = _loc_scores
    rows = []
    for t, (a, s) in {"t1": (0.0, 1.0), "t2": (1.0, 1.0), "t3": (0.0, 1.0)}.items():
        for arm, v in (("A", a), ("S", s)):
            rows.append(
                {
                    "task_id": t,
                    "arm": arm,
                    "seed": 1,
                    "class": "localization",
                    "f1": v,
                    "answer_ok": True,
                    "loc": loc(v, v),
                    "tokens": {"total_in": 1000 if arm == "A" else 800},
                    "wall_s": 10,
                }
            )
    md, data = report.build(rows)
    assert "## Localization (ranked answers" in md
    assert "| S-A | 3 | +0.667 [" in md and "| -200 [" in md  # func@10 delta, tokens delta
    assert data["loc"]["S"]["func@10"] == 1.0 and data["loc"]["A"]["tok_in"] == 1000


# ---- R6 (BEAT_SOTA A8): Codex CLI as a second agent, and the arms D / DS both agents have


def test_codex_runs_without_user_config_web_search_or_write_access():
    argv = codex_agent.codex_argv("codex", "gpt-x", "the prompt", Path("/w"), Path("/s/last.txt"), [], "high")
    assert argv[:2] == ["codex", "exec"] and argv[-1] == "the prompt"
    for flag in ("--json", "--ephemeral", "--ignore-user-config", "--skip-git-repo-check"):
        assert flag in argv
    assert argv[argv.index("-s") + 1] == "read-only" and argv[argv.index("-C") + 1] == "/w"
    assert argv[argv.index("-o") + 1] == "/s/last.txt" and argv[argv.index("-m") + 1] == "gpt-x"
    assert 'web_search="disabled"' in argv and 'model_reasoning_effort="high"' in argv


def test_codex_gets_the_server_setup_wrote_as_config_overrides(tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[mcp_servers.codeintel]\ncommand = "/py"\nargs = ["-P", "-m", "code_intel.mcp.server", "--db", '
        '"/g/db"]\nenv = {PYTHONUNBUFFERED = "1"}\n'
    )
    over = codex_agent.server_overrides(cfg)
    assert over == [
        "-c",
        'mcp_servers.codeintel.default_tools_approval_mode="approve"',
        "-c",
        'mcp_servers.codeintel.command="/py"',
        "-c",
        'mcp_servers.codeintel.args=["-P", "-m", "code_intel.mcp.server", "--db", "/g/db"]',
        "-c",
        'mcp_servers.codeintel.env={PYTHONUNBUFFERED = "1"}',
    ]
    assert codex_agent.server_overrides(tmp_path / "absent.toml") == []
    cfg.write_text('[mcp_servers.codeintel]\ncommand = "/py"\ndefault_tools_approval_mode = "prompt"\n')
    assert codex_agent.server_overrides(cfg).count('mcp_servers.codeintel.default_tools_approval_mode="prompt"') == 1


def test_parse_codex_reads_answer_tokens_tool_calls_and_cost():
    run_ = subprocess.run(
        [
            sys.executable,
            str(AB / "testdata" / "fake_codex.py"),
            "exec",
            "-o",
            os.devnull,
            "-c",
            'mcp_servers.codeintel.command="/py"',
            "q",
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    price = {"input": 2.0, "cached_input": 0.5, "output": 10.0}
    p = codex_agent.parse_codex(run_.stdout, "", None, price)
    assert p["tokens"] == {"input": 2000, "cache_creation": 0, "cache_read": 1000, "output": 200, "total_in": 3000, "total": 3200}
    assert p["cost_usd"] == pytest.approx((2000 * 2.0 + 1000 * 0.5 + 200 * 10.0) / 1e6)
    assert p["tool_calls"] == {"shell": 1, "mcp__codeintel__context": 1} and p["ci_sequence"] == ["context"]
    assert p["mcp_status"] == {"codeintel": "connected"} and not p["is_error"] and p["num_turns"] == 3
    assert '"answer"' in p["final_text"]
    assert codex_agent.parse_codex(run_.stdout, "", None, None)["cost_usd"] is None  # no pinned price, no $


def test_codex_run_that_never_calls_the_server_stands_but_a_failed_start_does_not():
    lazy = {"has_init": True, "mcp_lazy": True}
    assert run.mcp_problem("DS", {**lazy, "mcp_status": {"codeintel": "unknown"}}) == ""
    assert "failed" in run.mcp_problem("DS", {**lazy, "mcp_status": {"codeintel": "failed"}})
    # R6-SANITY 14:01: codex exec cancelled every call; the reason must reach the harness error
    cancelled = [
        {"type": "thread.started"},
        {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "server": "codeintel",
                "tool": "context",
                "status": "failed",
                "error": {"message": "MCP tool call cancelled: interactive approval is unavailable"},
            },
        },
    ]
    p = codex_agent.parse_codex("\n".join(json.dumps(e) for e in cancelled), "", "", None)
    assert p["mcp_status"] == {"codeintel": "failed"} and p["ci_errors"] == 1 and p["ci_error_answers"] == 0
    # R6-SANITY-CODEX 14:3x: the server ANSWERED "No symbol named X" (a guessed name): an answer, not a failed call
    answered = [
        {"type": "thread.started"},
        {
            "type": "item.completed",
            "item": {
                "type": "mcp_tool_call",
                "server": "codeintel",
                "tool": "callers",
                "status": "failed",
                "error": None,
                "result": {"content": [{"type": "text", "text": "No symbol named `x`."}]},
            },
        },
    ]
    a = codex_agent.parse_codex("\n".join(json.dumps(e) for e in answered), "", "", None)
    assert a["ci_errors"] == 0 and a["ci_error_answers"] == 1
    assert "interactive approval is unavailable" in run.mcp_problem("DS", {**lazy, **p})
    # Claude Code reports the server's status at start: anything but connected is not an MCP run
    assert "unknown" in run.mcp_problem("B", {"has_init": True, "mcp_status": {"codeintel": "unknown"}})


def test_arm_d_gives_claude_its_default_tools_without_web_or_writes():
    class Args:
        claude_bin, model, max_turns, isolation, effort, max_budget_usd = "claude", "m", 5, "settings", "", 0

    d = run.claude_argv(Args, "D", "q", Path("/x/mcp.json"))
    ds = run.claude_argv(Args, "DS", "q", Path("/x/mcp.json"))
    assert "--tools" not in d  # Claude Code's default tool set
    assert d[d.index("--disallowedTools") + 1] == "WebSearch,WebFetch"
    allowed = d[d.index("--allowedTools") + 1].split(",")
    assert "Task" in allowed and "Edit" not in allowed and "Write" not in allowed
    assert "mcp__codeintel" not in allowed and "mcp__codeintel" in ds[ds.index("--allowedTools") + 1]
    a = run.claude_argv(Args, "A", "q", Path("/x/mcp.json"))
    assert "--disallowedTools" not in a and a[a.index("--tools") + 1] == "Read,Grep,Glob,Bash"  # as before


def _tiny_repo(tmp_path: Path) -> tuple[Path, dict]:
    """A one-file git repo with a fixtures.yaml and one task that names Cart.total; returns (fixtures path, env)."""
    repo = tmp_path / "shop"
    (repo / "src" / "shop").mkdir(parents=True)
    (repo / "src" / "shop" / "cart.py").write_text(
        "class Cart:\n    def total(self):\n        return self.subtotal()\n\n    def subtotal(self):\n        return 0\n"
    )
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": GIT_SETTINGS,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    for cmd in (["git", "init", "-q", str(repo)], ["git", "add", "-A"], ["git", "commit", "-q", "-m", "init"]):
        subprocess.run(cmd, cwd=repo if cmd[1] != "init" else None, check=True, env=env)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, env=env, capture_output=True, text=True).stdout.strip()
    fx = tmp_path / "fixtures.yaml"
    fx.write_text(yaml.safe_dump({"shop": {"url": str(repo), "sha": sha, "describe": "a tiny shop library"}}))
    (tmp_path / "tasks").mkdir()
    (tmp_path / "tasks" / "t.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "shop-loc",
                "repo": "shop",
                "class": "localization",
                "question": "Where is the total computed?",
                "scoring": {"metric": "loc", "k": 10},
                "truth": {"items": ["src/shop/cart.py:Cart.total"], "source": "hand", "evidence": ["x"]},
            }
        )
    )
    return fx, env


def test_codex_arms_d_and_ds_end_to_end(tmp_path):
    """Codex D and DS on a tiny repo: DS runs `code-intel setup --agents codex` and Codex gets that server, D none."""
    fx, env = _tiny_repo(tmp_path)
    out, argv_log = tmp_path / "out", tmp_path / "argv.log"
    cmd = [
        sys.executable,
        str(AB / "run.py"),
        "--tasks",
        str(tmp_path / "tasks" / "*.yaml"),
        "--fixtures",
        str(fx),
        "--agent",
        "codex",
        "--model",
        "gpt-x",
        "--arms",
        "D,DS",
        "--seeds",
        "1",
        "--out",
        str(out),
        "--cache",
        str(tmp_path / "cache"),
        "--codex-bin",
        str(AB / "testdata" / "fake_codex.py"),
    ]
    r = subprocess.run(cmd, env={**env, "FAKE_ARGV_LOG": str(argv_log)}, capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:] + r.stdout[-2000:]
    rows = {x["arm"]: x for x in map(json.loads, (out / "results.jsonl").read_text().splitlines())}
    assert not rows["DS"].get("harness_error"), rows["DS"].get("harness_error")
    assert rows["DS"]["used_ci"] and rows["DS"]["setup_rules_sha"] == _rules_sha() and not rows["D"]["used_ci"]
    assert all(x["agent"] == "codex" and x["agent_version"] == "codex-cli 0.0.0-fake" for x in rows.values())
    assert all(x["metric"] == "func@10" and x["f1"] == 1.0 and x["cost_usd"] is None for x in rows.values())
    runs = [json.loads(x) for x in argv_log.read_text().splitlines()]
    servers = [[a for a in x["argv"] if a.startswith("mcp_servers.")] for x in runs]
    assert sorted(map(len, servers)) == [0, 5]  # DS: setup's command, args, env and limits of answers, its tools approved; D: no server
    assert json.loads((out / "batch.json").read_text())["agent"] == "codex"


def test_arms_an_agent_does_not_have_are_refused(tmp_path):
    fx, env = _tiny_repo(tmp_path)
    r = subprocess.run(
        [
            sys.executable,
            str(AB / "run.py"),
            "--tasks",
            str(tmp_path / "tasks" / "*.yaml"),
            "--fixtures",
            str(fx),
            "--agent",
            "codex",
            "--arms",
            "A",
            "--out",
            str(tmp_path / "o"),
            "--dry-run",
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert r.returncode != 0 and "not arms of agent codex" in r.stderr


def _r6_row(task: str, agent: str, model: str, arm: str, f: float, wall: float, cost: float) -> dict:
    loc = {"func@1": f, "func@5": f, "func@10": f, "file@1": f, "file@5": f, "all_gold": f, "recall@10": f, "mrr": f}
    return {
        "task_id": task,
        "class": "localization",
        "arm": arm,
        "seed": 1,
        "agent": agent,
        "model": model,
        "f1": f,
        "answer_ok": True,
        "loc": loc,
        "wall_s": wall,
        "cost_usd": cost,
        "tokens": {"total_in": 1000, "output": 100, "total": 1100},
    }


def test_r6_report_pits_our_best_config_against_the_best_agent_as_shipped():
    """BEAT_SOTA A17: configurations picked on DEV by func@5; per-task medians; the exact sign test below 10 discordant
    tasks, the bootstrap from 10; Holm across func@5 and file@5; the bar per group (pooled, each language)."""
    rows = []
    for i in range(8):
        t, lang = f"t{i}", ("go" if i < 4 else "rust")
        rows += [dict(_r6_row(t, "claude", "opus", "D", 0.0, 100, 1.0), seed=s, language=lang) for s in (1, 2, 3)]
        rows += [dict(_r6_row(t, "codex", "gpt", "D", 0.0, 200, 2.0), language=lang)]
        rows += [dict(_r6_row(t, "claude", "sonnet", "DS", 1.0, 10, 0.1), seed=s, language=lang) for s in (1, 2, 3)]
    rows[0]["loc"] = {**rows[0]["loc"], "func@5": 1.0}  # one of opus's 3 runs on t0 hits: the median stays 0
    md, data = report.build(rows)
    r6 = data["r6"]
    assert r6["picks"]["theirs"] == "claude/opus/D" and r6["picks"]["ours"] == "claude/sonnet/DS"
    pooled = r6["groups"]["pooled"]
    t5 = pooled["tests"]["func@5"]
    assert t5["method"] == "sign test" and (t5["wins"], t5["losses"]) == (8, 0) and t5["p"] == pytest.approx(2 / 256)
    assert pooled["holm"]["func@5"] == pytest.approx(4 / 256) and pooled["min_runs"] == 3
    assert pooled["wall_ratio"] == "0.10" and pooled["cost_ratio"] == "0.10" and pooled["verdict"] == "MET"
    assert "not met" in r6["groups"]["language go"]["verdict"]  # 4 tasks: p = 1/8 by the sign test
    assert "## R6 head-to-head" in md and "| D:opus |" in md  # mixed models: arm labels name the model
    slow = [dict(r, wall_s=90) if r["arm"] == "DS" else r for r in rows]
    assert "wall ratio > 0.2" in report.build(slow)[1]["r6"]["groups"]["pooled"]["verdict"]
    # HELD-OUT: the DEV report's picks are used as they are, never re-picked on held-out data
    dev = {"theirs": "codex/gpt/D", "ours": "claude/sonnet/DS", "on": "DEV (dev.json)"}
    assert report.build(rows, dev)[1]["r6"]["picks"]["theirs"] == "codex/gpt/D"
    # 12 discordant tasks: the paired bootstrap
    many = [
        dict(_r6_row(f"u{i}", a, m, arm, v, 10, 0.1))
        for i in range(12)
        for a, m, arm, v in (("claude", "opus", "D", 0.0), ("claude", "sonnet", "DS", 1.0))
    ]
    assert report.build(many)[1]["r6"]["groups"]["pooled"]["tests"]["file@5"]["method"] == "bootstrap"


@pytest.mark.parametrize(
    "pred",
    [
        "s.rs:Serializer.serialize_field(&'static str, &T)",  # types only: `str` is part of the type, not a name
        "s.rs:Serializer.serialize_field(&mut self, key: &'static str, value: &T)",  # the receiver is not a type
        "s.rs:Serializer.serialize_field(key: &'static std::primitive::str, value: &T)",  # a path prefix drops
    ],
)
def test_rust_overloads_match_the_gold_spelling(pred):
    """A11 gold (A11R-2) writes a Rust method defined once per trait impl with its parameter types, whitespace and
    names dropped: `Serializer.serialize_field(&'staticstr,&T)`."""
    gold = parse_item("s.rs:Serializer.serialize_field(&'staticstr,&T)")
    assert loc_metrics([parse_item(pred)], [gold])["func@1"] == 1.0
    other = parse_item("s.rs:Serializer.serialize_field(&'staticstr,u8)")
    assert loc_metrics([parse_item(pred)], [other])["func@1"] == 0.0


def test_ts_subjects_are_built_mounted_and_answers_unmounted(tmp_path, monkeypatch):
    """Until `build --repo X` parses TS/JS, a TS/JS subject is built on an empty stub with X at frontend/; answers
    lose that mount (every arm alike) unless the repo has a frontend/ of its own."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", GIT_SETTINGS)
    argv = run._build_argv("py", tmp_path, Path("/src/x"), tmp_path / "graph.db", frontend=True)
    assert argv[argv.index("--frontend") + 1] == "/src/x" and argv[argv.index("--repo") + 1] == str(tmp_path / "stub")
    assert (tmp_path / "stub" / ".git").is_dir()
    assert "--frontend" not in run._build_argv("py", tmp_path, Path("/src/x"), tmp_path / "g.db", frontend=False)
    ts = {"language": "tsjs"}
    assert run._unmount(ts, ["frontend/src/a.ts:A.f", "src/b.ts:g"], {"src/a.ts"}) == ["src/a.ts:A.f", "src/b.ts:g"]
    assert run._unmount(ts, ["frontend/a.ts:f"], {"frontend/a.ts"}) == ["frontend/a.ts:f"]  # the repo's own
    assert run._unmount({"language": "go"}, ["frontend/a.go:f"], set()) == ["frontend/a.go:f"]


def test_graph_health_refuses_a_graph_without_the_tasks_language(tmp_path, monkeypatch):
    counts = {".py": 40, ".ts": 0}
    monkeypatch.setattr(run.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(counts), ""))
    db = tmp_path / "graph.db"
    assert run.graph_health("py", db, {"python"}) == ""
    assert "no tsjs definitions" in run.graph_health("py", db, {"python", "tsjs"})
    assert json.loads((tmp_path / "health.json").read_text()) == counts
    assert run.graph_health("py", db, {None}) == ""  # a task without a language is not gated


@pytest.mark.parametrize(
    ("current", "expect_rel"),
    [
        (None, "graph.db"),  # code-intel before graph revisions: the database beside CURRENT's place
        ('{"rev": "r2", "sha": "abc"}', "graphs/r2/graph.db"),  # main since 316e25d: the published revision
        ('{"rev": "r9"}', "graph.db"),  # CURRENT names no folder
        ("{", "graph.db"),  # CURRENT unreadable
    ],
)
def test_the_harness_reads_the_graph_code_intel_published(tmp_path, monkeypatch, current, expect_rel):
    """imp1 (devbox) stopped at graph-health on main's graphs: it opened <state>/graph.db read-only, which no longer
    exists once a build publishes graphs/<rev>/, and Kuzu cannot create a database in read-only mode."""
    (tmp_path / "graphs" / "r2").mkdir(parents=True)
    if current is not None:
        (tmp_path / "CURRENT").write_text(current)
    db = tmp_path / "graph.db"
    assert run.published_db(db) == tmp_path / expect_rel
    seen = []
    monkeypatch.setattr(
        run.subprocess, "run", lambda argv, **k: seen.append(argv) or subprocess.CompletedProcess(argv, 0, '{".py": 3}', "")
    )
    assert run.graph_health("py", db, {"python"}) == "" and seen[0][-1] == str(tmp_path / expect_rel)
    assert (tmp_path / "health.json").exists()  # still kept beside --db, where prep looks


def test_rows_record_each_models_training_cutoff(tmp_path, monkeypatch):
    """A6 / A20(c): every model a run used, with its sourced cutoff; a model without one is unknown (None)."""
    assert all(e.get("source") and e.get("cutoff") for e in run.load_cutoffs().values())  # the shipped table: sourced
    (tmp_path / "c.yaml").write_text("models:\n  m1: {cutoff: 2026-03-01, source: u, as_of: '2026-12-16'}\n")
    table = run.load_cutoffs(tmp_path / "c.yaml")
    monkeypatch.setattr(run, "load_cutoffs", lambda: table)
    assert run.model_cutoffs("m1", None, "emb", "none") == {"m1": "2026-03-01", "emb": None}  # a date read back as text
    from pipeline_agent import parse_pipeline  # pyright: ignore[reportMissingImports]

    doc = {"answer": [], "llm_calls": 0, "usage": {}, "models": ["CodeRankEmbed"]}
    assert parse_pipeline(doc, "", None, False)["models_used"] == ["CodeRankEmbed"]


def test_report_retags_rows_from_the_current_tasks(tmp_path):
    (tmp_path / "t1.yaml").write_text("id: t1\nlanguage: go\nstrata: [H2, H3]\ntruth: {items: [a, b, c, d, e, f]}\n")
    rows = [{"task_id": "t1", "language": "go", "strata": []}, {"task_id": "other", "strata": ["H1"]}]
    out = report.retag(rows, str(tmp_path / "*.yaml"))
    assert out[0]["strata"] == ["H2", "H3"] and out[1]["strata"] == ["H1"]
    assert out[0]["gold_size"] == ">=5" and "gold_size" not in out[1]
    assert [report.gold_size(n) for n in (0, 1, 4, 5, 30)] == [None, "1", "2-4", ">=5", ">=5"]
    labels = [g for g, _ in report._r6_groups([*out, {"gold_size": "1"}])]
    assert labels[-2:] == ["gold 1", "gold >=5"]  # in size order, only the sizes the runs have
    b = {
        "tests": {"func@5": {"ci": None, "tasks": 3, "delta": 0.0, "method": "sign", "discordant": 0, "wins": 0, "losses": 0, "p": 1.0}},
        "holm": {},
        "ours": {"func@5": 0.5},
        "theirs": {"func@5": 0.5},
        "wall_ratio": "0.1",
        "cost_ratio": "0.1",
        "verdict": "NOT MET",
    }
    assert report._r6_group_lines("gold >=5", b)[0].endswith("| descriptive |")  # never a verdict
    assert report._r6_group_lines("language go", b)[0].endswith("| NOT MET |")


def test_proof_records_export_answers_not_numbers(tmp_path):
    """The LOC lane's PROOF.md generator re-scores records itself: answers per run, harness errors left out."""
    import proof_records  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    (tmp_path / "t.yaml").write_text("id: a11-tsjs-x-1\nlanguage: tsjs\nsource: frozen-tsjs owner__x-1\ntruth: {files: [src/a.ts]}\n")
    tasks = proof_records.instance_ids(str(tmp_path / "*.yaml"))
    row = {
        "task_id": "a11-tsjs-x-1",
        "agent": "claude",
        "model": "m",
        "arm": "D",
        "seed": 2,
        "wall_s": 1.5,
        "cost_usd": 0.1,
        "tokens": {"total": 9},
        "answer": ["frontend/src/a.ts:A.f", "src/b.ts:g", "src/a.ts:h"],
    }
    recs, left = proof_records.export([row, {**row, "seed": 3, "harness_error": "boom"}], tasks)
    assert recs == [
        {
            "task": "owner__x-1",
            "arm": "claude/m/D#r2",
            "ms": 1500,
            "cost_usd": 0.1,
            "tokens": 9,
            "top10": {"func": ["src/a.ts:A.f", "src/b.ts:g", "src/a.ts:h"], "file": ["src/a.ts", "src/b.ts"]},
        }
    ]
    assert left == [{"task_id": "a11-tsjs-x-1", "arm": "D", "seed": 3, "why": "boom"}]


def test_r7_patch_is_the_agents_change_only(tmp_path):
    """The baseline holds setup's files, so the patch is the agent's edits: changed and new files, not CLAUDE.md."""
    import resolve  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    work = tmp_path / "w"
    (work / "pkg").mkdir(parents=True)
    (work / "pkg" / "a.py").write_text("x = 1\n")
    (work / "CLAUDE.md").write_text("rules\n")
    (work / ".mcp.json").write_text("{}\n")
    hooks = resolve.Hooks(True)
    assert hooks.before("D", {"issue": "i"}, work, tmp_path, None, "py") == {}
    (work / "pkg" / "a.py").write_text("x = 2\n")
    (work / "pkg" / "b.py").write_text("y = 1\n")
    (work / "CLAUDE.md").write_text("rules, edited\n")
    out = hooks.after(work, tmp_path / "t.patch", {})
    assert out["patch_files"] == ["pkg/a.py", "pkg/b.py"] and "+x = 2" in (tmp_path / "t.patch").read_text()
    assert resolve.Hooks(False).before("DP", {}, work, tmp_path, None, "py") == {}  # off: nothing happens


def test_agent_output_goes_to_files_so_a_slow_reader_never_drops_it(tmp_path, monkeypatch):
    """a8-d: Claude Code dropped the end of a transcript when the harness read its pipe 30 s late. The agent now
    writes to raw/ files: a large output is kept whole, an empty stderr leaves no file, and a timeout keeps what was
    written and marks stderr."""
    import run  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    big = [sys.executable, "-c", "import sys; sys.stdout.write('x' * 2_000_000 + 'end')"]
    rc, out, err = run.run_agent(big, tmp_path, dict(os.environ), 60, tmp_path, "t__A__s1")
    assert (rc, len(out), out[-3:], err) == (0, 2_000_003, "end", "")
    assert (tmp_path / "t__A__s1.jsonl").read_text() == out and not (tmp_path / "t__A__s1.stderr").exists()

    started = subprocess.run

    def late(argv, **given):
        """The agent writes, and its time is over before it ends."""
        assert given["timeout"] == 60  # the limit reaches the program
        started(argv, **given)
        raise subprocess.TimeoutExpired(argv, given["timeout"])

    monkeypatch.setattr(run.subprocess, "run", late)
    slow = ["/bin/sh", "-c", "echo first; printf w >&2"]
    rc, out, err = run.run_agent(slow, tmp_path, dict(os.environ), 60, tmp_path, "t__A__s2")
    assert (rc, out, err) == (-9, "first\n", "w" + run.TIMEOUT_MARK)
    assert (tmp_path / "t__A__s2.stderr").read_text() == err


def test_a_run_that_lost_its_transcript_end_is_a_harness_error_not_a_miss():
    """go-jira-584 seed 2 (a8-d): exit 0, init and tool events, no result event. Its answer is unknown: a harness
    error. A timeout without a result stays the arm's miss."""
    import run  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    init = {"type": "system", "subtype": "init", "tools": ["Read"], "model": "m", "mcp_servers": []}
    lost = run.parse_stream([json.dumps(init), json.dumps({"type": "user", "message": {"content": []}})])
    assert lost["has_result_event"] is False
    assert "no result event" in run.run_problem("D", lost, {"exit_code": 0})
    assert run.run_problem("D", lost, {"exit_code": -9}) == ""
    assert run.run_problem("D", {**lost, "has_result_event": True}, {"exit_code": 0}) == ""


def test_agents_read_no_rules_file_but_the_arm_s_own(monkeypatch):
    """Work dirs under a workspace folder with its own rules gave every agent those rules and one shared
    memory. Every Claude run: no memory, no CLAUDE.md, --setting-sources project; S/DS/K/KC keep the work dir's own
    CLAUDE.md (their treatment) and exclude the ones above; G keeps the local settings its hook is in. Codex: no
    memories and no project docs, or only the work dir's AGENTS.md for those arms. Git stops at the work dir."""
    import argparse

    import codex_agent  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)
    import run  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    monkeypatch.setattr(run.Path, "home", lambda: Path("/home/u"))
    args = argparse.Namespace(
        claude_bin="claude", model="m", max_turns=5, isolation="settings", effort="", max_budget_usd=0, bundled_skills=["init"]
    )
    work = Path("/ws/jobs/ab-1/chi")
    base = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS": "1", "GIT_CEILING_DIRECTORIES": "/ws/jobs/ab-1"}
    assert run.claude_env("A", work) == {**base, "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1"} == run.claude_env("G", work)
    assert run.claude_env("S", work) == base == run.claude_env("K", work)

    def flag(argv, name):
        return argv[argv.index(name) + 1] if name in argv else None

    a, g = run.claude_argv(args, "A", "q", work / "m.json", work), run.claude_argv(args, "G", "q", work / "m.json", work)
    assert (flag(a, "--setting-sources"), flag(a, "--settings"), flag(g, "--setting-sources")) == ("project", None, "project,local")
    k = json.loads(flag(run.claude_argv(args, "K", "q", work / "m.json", work), "--settings") or "")
    assert (
        k["skillOverrides"] == {"init": "off"}
        and k["claudeMdExcludes"]
        == json.loads(flag(run.claude_argv(args, "S", "q", work / "m.json", work), "--settings") or "")["claudeMdExcludes"]
    )
    assert {"/ws/CLAUDE.md", "/ws/jobs/.claude/CLAUDE.md", "/ws/jobs/ab-1/CLAUDE.local.md", "/home/u/.claude/CLAUDE.md"} <= set(
        k["claudeMdExcludes"]
    )
    assert not any(p.startswith(str(work) + "/") for p in k["claudeMdExcludes"])  # the arm's own stays

    cx = codex_agent.codex_argv("codex", "m", "q", work, Path("/o"), [])
    own = codex_agent.codex_argv("codex", "m", "q", work, Path("/o"), [], own_rules=True)
    assert ["--disable", "memories"] == cx[cx.index("--disable") : cx.index("--disable") + 2] and "--ephemeral" in cx
    assert ("project_doc_max_bytes=0" in cx, "project_root_markers=[]" in own, "project_doc_max_bytes=0" in own) == (True, True, False)
    assert (
        run.AGENTS["codex"].env("S", work) == {"GIT_CEILING_DIRECTORIES": "/ws/jobs/ab-1"} and run.AGENTS["pipeline"].env("R", work) == {}
    )


def test_arm_dr_puts_a_frozen_ranked_list_in_the_prompt_of_arm_d(tmp_path):
    """DR = D + a pipeline's ranked candidates (the selection gap: half of all localization misses had the gold on
    screen). The list is frozen from one pipeline batch, the same for every run; a task without one stops the batch."""
    import candidates  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)
    import run  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    res = tmp_path / "results.jsonl"
    rows = [
        {"task_id": "t1", "answer": [f"a.py:f{i}" for i in range(12)]},
        {"task_id": "t2", "answer": ["b.py:g"]},
        {"task_id": "t3", "answer": ["c.py:h"], "harness_error": "x"},
    ]
    res.write_text("".join(json.dumps(r) + "\n" for r in rows))
    doc = candidates.build(res, "test batch")
    assert doc["tasks"] == {"t1": [f"a.py:f{i}" for i in range(10)], "t2": ["b.py:g"]} and len(doc["results_sha256"]) == 64
    f = tmp_path / "c.json"
    f.write_text(json.dumps(doc))
    cands = candidates.load_candidates(f)
    note = candidates.candidate_note("DR", "t1", cands)
    assert "\n1. a.py:f0\n" in note and "\n10. a.py:f9\n" in note and "a.py:f10" not in note
    assert candidates.candidate_note("D", "t1", cands) == ""
    assert run.claude_tools("DR", False) == run.claude_tools("D", False)
    assert run.claude_env("DR", Path("/w/x")) == run.claude_env("D", Path("/w/x"))
    assert run.arm_candidates("", ["D"], [{"id": "t9"}]) == {}
    with pytest.raises(SystemExit, match="need --candidates"):
        run.arm_candidates("", ["DR"], [{"id": "t1"}])
    with pytest.raises(SystemExit, match="no list for 1 task"):
        run.arm_candidates(str(f), ["D", "DR"], [{"id": "t1"}, {"id": "t9"}])
    res.write_text(json.dumps({"task_id": "t1", "answer": ["a"]}) + "\n" + json.dumps({"task_id": "t1", "answer": ["b"]}) + "\n")
    with pytest.raises(SystemExit, match="disagree"):
        candidates.build(res, "x")


def test_the_shipped_dr_candidates_cover_every_a11_dev_task():
    import candidates  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)
    import run  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    cands = candidates.load_candidates(AB / "candidates" / "a11-dev-R-a1c4804.json")
    ids = {t["id"] for t in run.load_tasks([str(AB / "tasks" / "a11-*.yaml")]) if t.get("split") == "dev"}
    assert len(ids) == 50 and set(cands) == ids and all(1 <= len(c) <= 10 for c in cands.values())


def test_r7_ungraded_stops_and_harness_errors_are_not_scored(tmp_path):
    """swebench's infra triage and missing runs stop the report; a harness error is listed, never a fail."""
    import r7_report  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    rep = {"submitted_ids": ["a", "b", "d", "e"], "resolved_ids": ["a"], "infra_failure_ids": ["b"], "error_ids": ["d", "e"]}
    applied, broken = tmp_path / "ok.log", tmp_path / "broken.log"
    applied.write_text("404 Client Error for http+docker://localhost/v1.54/images/create\n")
    broken.write_text(r7_report.APPLY_PATCH_FAIL + ":\npatch: **** malformed patch\n")
    assert r7_report.verdict(rep, "a", "x", applied) is True
    assert r7_report.verdict(rep, "e", "x", broken) is False  # the agent's patch does not apply: a fail
    for iid, log in (("b", broken), ("c", broken), ("d", applied), ("d", tmp_path / "missing.log")):
        with pytest.raises(SystemExit, match="ungraded"):  # infra, not submitted, an environment error, no log
            r7_report.verdict(rep, iid, "x", log)
    rows = [{"task_id": "t", "arm": "DP", "seed": 1, "model": "m", "harness_error": "code-intel plan exit 2, no plan"}]
    assert r7_report.grade(rows, {}, tmp_path, tmp_path) == []
    assert "not scored: 1 of 1" in "\n".join(r7_report.harness_errors(rows))


def test_r7_plan_goes_into_dp_prompt_as_evidence(tmp_path):
    import resolve  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    fake = tmp_path / "py"
    fake.write_text('#!/bin/sh\necho "PLAN $*"\n')
    fake.chmod(0o755)
    work, side, src = tmp_path / "w", tmp_path / "side", tmp_path / "src"
    work.mkdir()
    src.mkdir()
    pre = resolve.Hooks(True).before("DP", {"issue": "boom on save"}, work, side, Path("/g/graph.db"), str(fake), src)
    assert pre["evidence"].startswith(resolve.PLAN_NOTE.split("{plan}")[0])
    # the plan runs in the pristine checkout, never in the agent's work dir
    assert f"plan --repo {src} --db {side}/graph/graph.db --limit 5 -- boom on save" in pre["evidence"]
    assert pre["plan_error"] == "" and pre["plan_s"] >= 0
    fake.write_text("#!/bin/sh\nexit 3\n")
    (tmp_path / "w2").mkdir()
    pre = resolve.Hooks(True).before("DP", {"issue": "x"}, tmp_path / "w2", side, Path("/g/graph.db"), str(fake), src)
    assert pre["evidence"] == "" and "exit 3" in pre["plan_error"]
    assert run.run_problem("DP", {}, {"plan_error": pre["plan_error"]}) == pre["plan_error"]


# A stand-in for `code-intel plan` (28ad109) with its two git behaviours: a staleness note when the checkout's HEAD
# is not the graph's commit (cli_graph staleness_note), and the fixes in the checkout's own history (contextpack
# history.past_fixes), which it reads only at the graph's commit.
R7_FAKE_PLAN = """#!{py}
import json, subprocess, sys
from pathlib import Path
a = sys.argv[sys.argv.index("plan") + 1:]
repo, db = a[a.index("--repo") + 1], Path(a[a.index("--db") + 1])
def git(*c):
    p = subprocess.run(["git", "-C", repo, *c], capture_output=True, text=True)
    return p.stdout.strip() if p.returncode == 0 else None
built, head = json.loads((db.parent / "manifest.json").read_text())["be_commit_sha"], git("rev-parse", "HEAD")
if head and head != built:
    print(f"Note: the graph is built at {{built[:8]}}, HEAD is {{head[:8]}}; run `code-intel build --incremental`.")
print("Candidate functions and impact")
print("1. prices.py:1-3 total [search] prices")
print("")
print("Recent fixes in the same files")
if head is None:
    print("Local Git history unavailable.")
elif head != built:
    print("Graph revision differs from HEAD. Rebuild before consulting history.")
else:
    log = git("log", "--no-merges", "-n", "40", "--format=%H %s", "HEAD", "--", "prices.py").splitlines()
    fixes = [ln for ln in log if "fix" in ln.lower()]
    for ln in fixes:
        print(f"- {{ln[:12]}} {{ln[41:]}} [prices.py]")
    if not fixes:
        print("No fix subject found in recent local file history.")
"""


def _r7_upstream(tmp_path: Path) -> list[str]:
    """A subject repo of four commits: the third is the task's base, the fourth is the fix to come."""
    import resolve  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    up = tmp_path / "up"
    up.mkdir()
    resolve._git(up, "init", "-q")
    for i, msg in enumerate(("Add prices", "Fix rounding bug in prices", "Refactor totals", "Fix the issue to come")):
        (up / "prices.py").write_text(f"total = {i}\n")
        resolve._git(up, "add", "prices.py")
        resolve._git(up, "commit", "-q", "--no-gpg-sign", "-m", msg)
    return resolve._git(up, "rev-list", "--reverse", "HEAD").split()


def test_r7_dp_checkout_holds_the_base_with_every_ancestor_and_nothing_newer(tmp_path, monkeypatch):
    import resolve  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", GIT_SETTINGS)
    shas = _r7_upstream(tmp_path)
    fx, cache = {"sha": shas[2], "url": (tmp_path / "up").as_uri()}, tmp_path / "c"
    shallow = run.ensure_source(cache, "subj", fx, {})  # as R6 fetches a remote subject: that commit alone
    assert run._is_shallow(shallow)
    src = run.ensure_source(cache, "subj", fx, {}, ancestry=True)  # R7's DP: the shallow checkout is replaced
    assert src == shallow and not run._is_shallow(src) and resolve._git(src, "rev-parse", "HEAD").strip() == shas[2]
    assert resolve._git(src, "rev-list", "--count", "HEAD").strip() == "3"
    assert resolve._git(src, "for-each-ref").strip() == ""  # no branch or tag names anything
    with pytest.raises(subprocess.CalledProcessError):
        resolve._git(src, "cat-file", "-e", shas[3])  # the fix to come is not in it at all
    assert run.ensure_source(cache, "subj", fx, {"subj": str(tmp_path / "up")}, ancestry=True) == src  # kept as is


def test_r7_dp_plan_has_no_staleness_note_and_lists_the_fixes_before_the_base(tmp_path, monkeypatch):
    """sq-plan 18:18: in the agent's work dir (a one-commit baseline) the plan opened with a false staleness note and
    read no history. In the pristine checkout it has neither, and lists the base's own fix, never the one to come."""
    import resolve  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    monkeypatch.setenv("GIT_CONFIG_GLOBAL", GIT_SETTINGS)
    shas = _r7_upstream(tmp_path)
    src = run.ensure_source(tmp_path / "c", "subj", {"sha": shas[2], "url": (tmp_path / "up").as_uri()}, {}, ancestry=True)
    side, work, fake = tmp_path / "side", tmp_path / "w", tmp_path / "py"
    (side / "graph").mkdir(parents=True)
    (side / "graph" / "manifest.json").write_text(json.dumps({"be_commit_sha": shas[2]}))
    fake.write_text(R7_FAKE_PLAN.format(py=sys.executable))
    fake.chmod(0o755)
    run.ensure_export(tmp_path / "c", "subj", {"sha": shas[2]}, src)
    work.mkdir()
    (work / "prices.py").write_text("total = 2\n")
    pre = resolve.Hooks(True).before("DP", {"issue": "totals round"}, work, side, Path("/g/graph.db"), str(fake), src)
    assert pre["plan_error"] == ""  # with --repo = the work dir: "the plan opens with a staleness note ..."
    plan = pre["evidence"].split("\n\n", 2)[2]
    assert not plan.startswith(resolve.STALE_NOTE)
    assert pre["plan_fixes"] == 1 == pre["plan_fix_ancestors"] and "Fix rounding bug in prices" in plan
    assert "the issue to come" not in plan and pre["plan_history_note"] == ""
    text, _, why = resolve.plan_evidence(str(fake), work, side / "graph" / "graph.db", "x")  # the old wiring
    assert text.startswith(resolve.STALE_NOTE) and "staleness note" in why
    assert run.run_problem("DP", {}, {"plan_error": why}) == why


def test_r7_plan_problem_reads_the_note_and_the_history_section():
    import resolve  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    head = "Candidate functions and impact\n1. a.py:1-2 f [search]\n\nRecent fixes in the same files\n"
    ok = head + "- 0123456789ab Fix x [a.py • x]\n  the reason\n"
    assert resolve.plan_problem(ok) == "" and resolve.plan_history(ok) == {"fixes": 1, "note": ""}
    assert "staleness note" in resolve.plan_problem("Note: the graph is 3 commits behind HEAD; run it.\n" + ok)
    for off in resolve.HISTORY_OFF:  # the checkout is not a repo, or not at the graph's commit: no history read
        assert resolve.plan_problem(head + off).startswith("the plan read no history")
    for read in ("No fix subject found in recent local file history.", "History unavailable or timed out."):
        assert resolve.plan_problem(head + read) == "" and resolve.plan_history(head + read) == {"fixes": 0, "note": read}


def test_resolve_lets_the_agents_edit_and_refuses_other_arms():
    class Args(_SkillArgs):
        resolve = True
        tool_search = False

    allowed = run.claude_argv(Args, "DP", "q", Path("/x/mcp.json"))
    allowed = allowed[allowed.index("--allowedTools") + 1].split(",")
    assert {"Edit", "Write", "Read"} <= set(allowed) and allowed.count("Read") == 1
    from codex_agent import codex_argv  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    argv = codex_argv("codex", "m", "q", Path("/w"), Path("/o"), [], "", "workspace-write")
    assert argv[argv.index("-s") + 1] == "workspace-write"
    with pytest.raises(SystemExit, match="--resolve runs arms"):
        run.check_resolve(Args, ["A", "D"])
    with pytest.raises(SystemExit, match="with --resolve only"):
        run.check_resolve(_SkillArgs, ["DP"])
    assert run.score_answer({"scoring": {"metric": "swebench"}}, None, set())["metric"] == "resolved"
    prompt = run.build_prompt({"class": "resolve", "question": "Fix it.", "answer_spec": "Edit."}, {"describe": "x"})
    assert "Do not modify" not in prompt and "JSON" not in prompt and "Fix it." in prompt


def test_r7_report_shows_every_dp_plan_was_sound():
    """sq-plan 18:18: DP runs whose plan opened with a staleness note or read no history were void. The report shows
    the counts (both must be 0) and what the plans held; D runs have no plan, and a batch without DP no section."""
    import r7_report  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    def row(arm, **plan):
        return {"task_id": "t", "arm": arm, "agent": "claude", "model": "m", "seed": 1, **plan}

    ok = {"plan_error": "", "plan_history_note": "", "plan_s": 4.0, "plan_chars": 4000, "plan_fixes": 3, "plan_fix_ancestors": 20}
    rows = [
        row("D"),
        row("DP", **ok),
        row("DP", **{**ok, "plan_s": 6.0, "plan_fixes": 2, "plan_fix_ancestors": 30}),
        row(
            "DP",
            **{
                **ok,
                "plan_error": "the plan read no history: Local Git history unavailable.",
                "plan_history_note": "Local Git history unavailable.",
                "plan_fixes": 0,
            },
        ),
    ]
    out = r7_report.plan_health(rows)
    assert out[-1] == "| claude/m/DP | 3 | 1 | 1 | 4.0 | 4000 | 1.7 | 20 |"
    assert r7_report.plan_health([row("D")]) == []


def test_r7_batch_to_predictions_to_report(tmp_path):
    """run.py --resolve keeps the fake agent's edit as the run's patch; r7_predictions makes swebench's input from it;
    r7_report joins swebench's report back, and stops on a run nobody graded."""
    repo = tmp_path / "shop"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "cart.py").write_text("def total():\n    return 0\n")
    env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": GIT_SETTINGS,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "init"]):
        subprocess.run(["git", *cmd], cwd=repo, check=True, env=env)
    sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, env=env, capture_output=True, text=True).stdout.strip()
    (tmp_path / "fx.yaml").write_text(yaml.safe_dump({"shop": {"url": str(repo), "sha": sha, "describe": "a shop"}}))
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    (tasks / "t.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "r7-shop-1",
                "repo": "shop",
                "class": "resolve",
                "source": "swe-bench-verified shop__shop-1",
                "strata": ["H1"],
                "question": "Fix it.",
                "scoring": {"metric": "swebench"},
                "truth": {"items": [], "instance_id": "shop__shop-1", "source": "swe-bench-verified", "evidence": ["t"]},
            }
        )
    )
    out = tmp_path / "out"
    cmd = [
        sys.executable,
        str(AB / "run.py"),
        "--resolve",
        "--tasks",
        str(tasks / "*.yaml"),
        "--fixtures",
        str(tmp_path / "fx.yaml"),
        "--arms",
        "D",
        "--seeds",
        "1",
        "--out",
        str(out),
        "--claude-bin",
        str(AB / "testdata" / "fake_claude.py"),
        "--cache",
        str(tmp_path / "cache"),
        "--model",
        "fake-model",
    ]
    p = subprocess.run(cmd, capture_output=True, text=True, env={**env, "FAKE_EDIT": "src/cart.py=def total():\n    return 1\n"})
    assert p.returncode == 0, p.stderr[-2000:]
    row = json.loads((out / "results.jsonl").read_text())
    assert row["patch_files"] == ["src/cart.py"] and row["metric"] == "resolved", row
    assert "+    return 1" in Path(row["patch_file"]).read_text()
    preds = tmp_path / "preds"
    r = subprocess.run(
        [sys.executable, str(AB / "r7_predictions.py"), str(out), "--tasks", str(tasks / "*.yaml"), "--out", str(preds)],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    (pred,) = [json.loads(x) for f in preds.glob("*.jsonl") for x in f.read_text().splitlines()]
    assert pred["instance_id"] == "shop__shop-1" and pred["model_name_or_path"] == "claude/fake-model/D#r1"
    reports, md = tmp_path / "reports", tmp_path / "r7.md"
    report = [
        sys.executable,
        str(AB / "r7_report.py"),
        str(out),
        "--tasks",
        str(tasks / "*.yaml"),
        "--reports",
        str(reports),
        "--logs",
        str(tmp_path / "logs"),
        "--out",
        str(md),
    ]
    r = subprocess.run(report, capture_output=True, text=True)
    assert r.returncode != 0 and "ungraded" in r.stderr  # never read as a pass or a fail
    reports.mkdir()
    (reports / "claude__fake-model__D#r1.claude__fake-model__D__r1.json").write_text(
        json.dumps({"submitted_ids": ["shop__shop-1"], "resolved_ids": ["shop__shop-1"]})
    )
    r = subprocess.run(report, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "| claude/fake-model/D | 1 | 100.0% |" in md.read_text()
    (rec,) = [json.loads(x) for x in md.with_suffix(".records.jsonl").read_text().splitlines()]
    assert rec["resolved"] is True and rec["arm"] == "claude/fake-model/D#r1" and rec["top10"]["file"] == ["src/cart.py"]


def test_a_java_constructor_is_not_its_class():
    """A11R-2: a constructor is a method, and a class its own item. A Java file is named after its class, so its stem
    is not a module prefix to strip (it folded `Table1.Table1` into `Table1`); package directories still are."""
    j = "src/main/java/org/x/Table1.java"
    assert parse_item(f"{j}:Table1.Table1").key() != parse_item(f"{j}:Table1").key()
    assert parse_item(f"{j}:org.x.Table1.run").key() == f"{j}:Table1.run"
    assert parse_item("pkg/core.py:core.Context.invoke").key() == "pkg/core.py:Context.invoke"  # Python as before
    gold = [f"{j}:Table1", f"{j}:Table1.Table1"]
    assert score_items([f"{j}:Table1"], gold)["lenient"]["tp"] == 1  # the class hits the class only


def test_report_reprices_codex_runs_from_their_tokens(tmp_path):
    """A Codex run recorded before its model had a sourced price is priced from its tokens by the parser's own formula;
    a Claude run, a priced run and an unpriced model are left alone."""
    from codex_agent import (  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)
        _tokens,
        cost_usd,
    )

    usage = Counter(input_tokens=47612, cached_input_tokens=37718, output_tokens=288)
    (tmp_path / "p.toml").write_text("[models.m]\ninput = 8.0\ncached_input = 0.4\noutput = 40.0\n")
    rows = [
        {"agent": "codex", "model": "m", "cost_usd": None, "tokens": _tokens(usage)},
        {"agent": "codex", "model": "other", "cost_usd": None, "tokens": _tokens(usage)},
        {"agent": "claude", "model": "m", "cost_usd": None, "tokens": _tokens(usage)},
    ]
    out = report.reprice(rows, tmp_path / "p.toml")
    assert out[0]["cost_usd"] == cost_usd(usage, {"input": 8.0, "cached_input": 0.4, "output": 40.0}) == 0.105759
    assert out[0]["cost_repriced"] and out[1:] == rows[1:]


def test_rescore_scores_old_runs_with_this_scorer():
    """A run scored before 87bcefc folded the constructor into its class; scored again it is two gold items, and
    only the moved run is listed."""
    import rescore  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    j = "src/Table1.java"
    task = {
        "id": "t",
        "repo": "r",
        "class": "localization",
        "scoring": {"metric": "loc", "k": 10},
        "truth": {"items": [f"{j}:Table1", f"{j}:Table1.Table1", f"{j}:Table1.run"], "files": [j]},
    }
    row = {"task_id": "t", "arm": "D", "seed": 1, "answer": [f"{j}:Table1.run"], "metric": "loc"}
    fresh = run.score_answer(task, row["answer"], {j})
    stale = {**row, **fresh, "loc": {**fresh["loc"], "recall@10": 0.5}}  # what a folded gold (2 items) gave
    out, moved = rescore.rescore([stale, {**row, **fresh}], {"t": task}, lambda repo: {j})
    assert out[0]["loc"]["recall@10"] == round(1 / 3, 4) and out[1] == {**row, **fresh}
    assert moved == ["t D s1: loc"]


def test_a17_tests_and_holm():
    import stats  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    assert stats.sign_test_p(5, 0) == pytest.approx(2 / 32) and stats.sign_test_p(0, 0) == 1.0
    assert stats.holm({"a": 0.01, "b": 0.04}) == {"a": 0.02, "b": 0.04}
    assert stats.holm({"a": 0.03, "b": 0.02}) == {"b": 0.04, "a": 0.04}  # step-down keeps the order monotone
    med = stats.task_medians([{"task_id": "t", "x": v} for v in (0.0, 1.0, 1.0)], {"x": lambda r: r["x"]})
    assert med == {"t": {"runs": 3, "x": 1.0}}


# ------------------------------------------------------------------------------------------------ arms K and KC


class _SkillArgs:
    claude_bin, model, max_turns, isolation, effort, max_budget_usd = "claude", "m", 5, "settings", "", 0
    bundled_skills = ("debug", "verify")


@pytest.mark.parametrize("arm", ["K", "KC"])
def test_skill_arms_can_invoke_skills_and_switch_off_the_bundled_ones(arm):
    argv = run.claude_argv(_SkillArgs, arm, "q", Path("/x/mcp.json"))
    assert "--disable-slash-commands" not in argv  # it removes the Skill tool and every skill
    assert "Skill" in argv[argv.index("--tools") + 1].split(",")
    allowed = argv[argv.index("--allowedTools") + 1]
    assert "Skill" in allowed.split(",") and "Bash(code-intel sites:*)" in allowed
    assert json.loads(argv[argv.index("--settings") + 1]) == {"skillOverrides": {"debug": "off", "verify": "off"}}


def test_other_arms_keep_skills_disabled():
    argv = run.claude_argv(_SkillArgs, "S", "q", Path("/x/mcp.json"))
    assert "--disable-slash-commands" in argv and "Skill" not in argv[argv.index("--tools") + 1].split(",")


def test_parse_stream_records_skill_use_and_code_intel_cli_calls():
    lines = [
        json.dumps({"type": "system", "subtype": "init", "tools": ["Bash", "Skill"], "skills": ["code-intel-impact"]}),
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "id": "1",
                    "content": [
                        {"type": "tool_use", "name": "Skill", "input": {"skill": "code-intel-impact"}},
                        {"type": "tool_use", "name": "Bash", "input": {"command": "code-intel sites Cart.total"}},
                        {"type": "tool_use", "name": "Read", "input": {"file_path": "/w/.claude/skills/code-intel-why/SKILL.md"}},
                    ],
                },
            }
        ),
    ]
    p = run.parse_stream(lines)
    assert p["skill_sequence"] == ["code-intel-impact", "read:code-intel-why"] and p["used_skill"]
    assert p["cli_sequence"] == ["sites"] and p["used_ci"] and p["n_ci_calls"] == 1
    assert p["init_skills"] == ["code-intel-impact"] and "Skill" in p["init_tools"]


@pytest.mark.parametrize(
    ("row", "problem"),
    [
        ({"init_tools": ["Bash"], "init_skills": ["code-intel-impact"]}, "Skill tool missing"),
        ({"init_tools": ["Skill"], "init_skills": []}, "pack skills not listed"),
        ({"init_tools": ["Skill"], "init_skills": ["code-intel-impact", "debug"]}, "other than the pack"),
        ({"init_tools": ["Skill"], "init_skills": ["code-intel-impact"]}, ""),
    ],
)
def test_skill_problem_rejects_a_run_that_is_not_a_skill_run(row, problem):
    found = run.skill_problem("K", {"has_init": True, "skills_installed": ["code-intel-impact"], **row})
    assert (problem in found) if problem else found == ""
    assert run.skill_problem("S", {"has_init": True, **row}) == ""


@pytest.mark.parametrize(("arm", "has_mcp"), [("K", True), ("KC", False)])
def test_skills_setup_installs_the_pack_with_or_without_the_server(tmp_path, arm, has_mcp):
    shipped = subprocess.run([sys.executable, "-P", "-c", "import code_intel.skills.install"], cwd=tmp_path)
    if shipped.returncode != 0:  # imported as the harness imports it: outside any checkout
        pytest.skip("this code-intel has no skill pack")
    work, side = tmp_path / "work", tmp_path / "side"
    (side / "graph").mkdir(parents=True)
    work.mkdir()
    cfg, info = run.apply_skills_setup(sys.executable, work, arm, side / "graph" / "graph.db", side)
    assert (cfg is not None) == has_mcp == (work / ".mcp.json").exists()
    assert "code-intel-impact" in info["skills_installed"]
    assert (work / ".code-intel").resolve() == (side / "graph").resolve()  # the CLI's default graph path


def test_parse_stream_says_whether_a_skill_came_before_the_first_grep():
    def stream(*calls):
        content = [{"type": "tool_use", "name": n, "input": i} for n, i in calls]
        return [json.dumps({"type": "assistant", "message": {"id": "1", "content": content}})]

    skill = ("Skill", {"skill": "code-intel-impact"})
    grep = ("Grep", {"pattern": "x"})
    assert run.parse_stream(stream(skill, grep))["skill_before_grep"] is True
    assert run.parse_stream(stream(grep, skill))["skill_before_grep"] is False
    assert run.parse_stream(stream(skill))["skill_before_grep"] is True  # no Grep at all
    assert run.parse_stream(stream(grep))["skill_before_grep"] is None  # no skill used


def test_report_skill_section_counts_skill_use_and_turn1_cost_against_s():
    rows = []
    for i in range(4):
        for arm, first, skills in (("S", 1000, []), ("K", 1300, ["code-intel-impact"]), ("KC", 400, [])):
            rows.append(
                {
                    "task_id": f"t{i}",
                    "class": "impact",
                    "arm": arm,
                    "seed": 1,
                    "f1": 0.5,
                    "answer_ok": True,
                    "tokens": {"total_in": 2000, "output": 10},
                    "num_turns": 3,
                    "first_turn_in": first,
                    "used_ci": True,
                    "n_ci_calls": 1,
                    "ci_sequence": [],
                    "used_skill": bool(skills),
                    "skill_sequence": skills,
                    "skill_before_grep": True if skills else None,
                    "cli_sequence": ["sites"] if arm == "KC" else [],
                }
            )
    md, data = report.build(rows)
    assert "## Skill pack (arms K, KC)" in md
    assert data["skills"]["K"]["used"] == 1.0 and data["skills"]["K"]["by_name"] == {"code-intel-impact": 4}
    assert data["skills"]["KC"]["cli"] == 1.0 and math.isnan(data["skills"]["KC"]["before_grep"])
    assert data["skills"]["turn1_minus_S"]["K"] == [300.0] * 4 and "K−S +300" in md
    old = [{k: v for k, v in r.items() if k != "skill_before_grep"} for r in rows]  # rows of an older harness
    assert math.isnan(report.build(old)[1]["skills"]["K"]["before_grep"])  # unknown, not 0 %


# ---- BEAT_SOTA A8 arm (3) and A10 arm (5): a retrieval pipeline as an arm of the R6 head-to-head


def test_pipeline_answer_becomes_an_agent_row_and_is_priced_by_the_harness(tmp_path):
    import pipeline_agent  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    doc = {
        "answer": ["a.py:f", "b.py:g"],
        "llm_calls": 1,
        "usage": {"model": "m", "input_tokens": 3000, "cached_input_tokens": 1000, "output_tokens": 200},
    }
    p = pipeline_agent.parse_pipeline(doc, "", {"input": 1.0, "cached_input": 0.1, "output": 5.0})
    assert extract_answer(p["final_text"])[0] == ["a.py:f", "b.py:g"]
    assert p["cost_usd"] == pytest.approx((2000 * 1.0 + 1000 * 0.1 + 200 * 5.0) / 1e6) and p["tokens"]["total"] == 3200
    no_llm = pipeline_agent.parse_pipeline({"answer": [], "llm_calls": 0}, "", None)
    assert no_llm["cost_usd"] == 0.0  # arm R: no tokens, $0 even with no price pinned
    assert pipeline_agent.parse_pipeline(doc, "", None)["cost_usd"] is None  # LLM tokens, no price: n/a
    # codex-sota (A10): a call that was made but reported no usage (it timed out) may have been billed: n/a, not $0
    timed = {"answer": [], "llm_calls": 1, "usage": None, "failure": "TimeoutError", "points": [{"symbol": "a.py:f"}]}
    t = pipeline_agent.parse_pipeline(timed, "", {"input": 1.0, "cached_input": 0.1, "output": 5.0})
    assert t["cost_usd"] is None and t["pipeline_failure"] == "TimeoutError" and t["points"] == [{"symbol": "a.py:f"}]
    assert pipeline_agent.pipeline_problem("RL", t) == ""  # the run stands: a miss of arm RL
    assert load_prices()["gpt-6-luna"]["source"].startswith("https://")
    assert pipeline_agent.read_answer(tmp_path / "missing.json")[1].startswith("no readable answer.json")


@pytest.mark.parametrize(("arm", "calls", "ok"), [("R", 0, True), ("R", 1, False), ("RL", 1, True), ("RL", 2, False), ("RL", 0, False)])
def test_pipeline_arm_is_defined_by_its_number_of_llm_calls(arm, calls, ok):
    import pipeline_agent  # pyright: ignore[reportMissingImports]  # on sys.path at run time (eval/agent_ab, see the top)

    problem = pipeline_agent.pipeline_problem(arm, {"llm_calls": calls})
    assert (problem == "") is ok
    assert pipeline_agent.pipeline_problem("S", {"llm_calls": 5}) == ""


def test_pipeline_arms_r_and_rl_end_to_end(tmp_path):
    """R and RL on a tiny repo: the pipeline finds the graph where a user's build puts it, gets the same prompt as the
    agents, and its rows are scored like theirs; a pipeline that breaks its arm's LLM-call count is a harness error."""
    fx, env = _tiny_repo(tmp_path)
    cmd = [
        sys.executable,
        str(AB / "run.py"),
        "--tasks",
        str(tmp_path / "tasks" / "*.yaml"),
        "--fixtures",
        str(fx),
        "--agent",
        "pipeline",
        "--model",
        "m",
        "--arms",
        "R,RL",
        "--seeds",
        "1",
        "--cache",
        str(tmp_path / "cache"),
        "--pipeline-bin",
        str(AB / "testdata" / "fake_pipeline.py"),
    ]
    r = subprocess.run([*cmd, "--out", str(tmp_path / "out")], env=env, capture_output=True, text=True, timeout=600)
    assert r.returncode == 0, r.stderr[-2000:] + r.stdout[-2000:]
    rows = {x["arm"]: x for x in map(json.loads, (tmp_path / "out" / "results.jsonl").read_text().splitlines())}
    assert not rows["R"].get("harness_error") and not rows["RL"].get("harness_error"), rows
    assert rows["R"]["f1"] == 1.0 and rows["R"]["cost_usd"] == 0.0 and rows["RL"]["tokens"]["total_in"] == 4000
    assert all(x["agent"] == "pipeline" and x["agent_version"] == "fake-pipeline 0.0.0" for x in rows.values())
    bad = subprocess.run(
        [*cmd, "--out", str(tmp_path / "bad")], env={**env, "FAKE_LLM_CALLS": "2"}, capture_output=True, text=True, timeout=600
    )
    assert bad.returncode == 0, bad.stderr[-2000:]
    errs = [x.get("harness_error") or "" for x in map(json.loads, (tmp_path / "bad" / "results.jsonl").read_text().splitlines())]
    assert all("must make exactly" in e for e in errs)
    # stopped at --timeout: a miss (as an agent's timeout is), never a harness error; RL's cost unknown, R's $0
    slow = subprocess.run(
        [*cmd, "--timeout", "1", "--out", str(tmp_path / "slow")],
        env={**env, "FAKE_SLEEP": "5"},
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert slow.returncode == 0, slow.stderr[-2000:]
    late = {x["arm"]: x for x in map(json.loads, (tmp_path / "slow" / "results.jsonl").read_text().splitlines())}
    assert all(not x.get("harness_error") and x["pipeline_timed_out"] and x["f1"] == 0.0 for x in late.values()), late
    assert late["R"]["cost_usd"] is None and late["RL"]["cost_usd"] is None
