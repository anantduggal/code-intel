"""An issue enters through the public surfaces and leaves with verifiable evidence."""

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.server.fastmcp import FastMCP

from code_intel.advanced.gitutil import git_env
from code_intel.advanced.mcp import enabled_advanced_tools, register_advanced_tools
from code_intel.advanced.resolve import NodeInfo
from code_intel.advanced.tests_for import SelectedTest
from code_intel.cli import cli
from code_intel.contextpack.callers import direct_callers
from code_intel.contextpack.history import past_fixes
from code_intel.contextpack.plan import _checks
from code_intel.db import KuzuAdapter
from code_intel.tests.graph_fixture import build_python_graph
from search.build import write_search_indexes
from search.text_repr import generate_text_representations


def _commit(root: Path, subject: str) -> str:
    git = ["git", "-c", "user.email=dev@example.com", "-c", "user.name=Dev"]
    subprocess.run([*git, "commit", "-qam", subject], cwd=root, env=git_env(), check=True)
    return subprocess.check_output([*git, "rev-parse", "HEAD"], cwd=root, env=git_env(), text=True).strip()


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("plan")
    graph = build_python_graph(
        root,
        {
            "prices.py": (
                "def discount_rate(amount):\n"
                "    if amount > 100:\n"
                "        return 0.2\n"
                "    return 0\n"
                "def tax(amount): return amount / 10\n"
                "def checkout(amount): return tax(amount) - discount_rate(amount)\n"
            ),
            "tests/test_prices.py": "from prices import discount_rate\ndef test_discount_rate(): assert discount_rate(110)\n",
        },
    )
    sha = _commit(root, "Fix discount_rate for large orders\n\nWe cap the rebate because totals cannot be negative.")
    index = root / ".code-intel"
    index.mkdir()
    with KuzuAdapter(index / "graph.db") as adapter:
        adapter.init_db()
        adapter.bulk_load(graph)
    write_search_indexes(graph, index, generate_text_representations(graph), source_roots={"": root})
    (index / "manifest.json").write_text(json.dumps({"be_commit_sha": sha}))
    return root


def _cli(shop: Path, *args: str) -> str:
    result = CliRunner().invoke(cli, ["plan", "--repo", str(shop), *args], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return result.output


def test_plan_cites_actual_function_call_site_test_and_fix(shop: Path):
    answer = json.loads(_cli(shop, "discount_rate", "--json", "--limit", "1"))
    (target,) = answer["targets"]
    assert (target["file"], target["name"], target["start"], target["end"]) == ("prices.py", "discount_rate", 1, 4)
    (caller,) = target["callers"]
    assert (caller["name"], caller["line"]) == ("checkout", 6)
    assert answer["commands"] == ["pytest tests/test_prices.py::test_discount_rate"]
    (fix,) = answer["fixes"]
    assert "discount_rate" in fix["matched_terms"]
    assert fix["file"] == "prices.py" and "because" in fix["reason"]
    assert fix["sha"] == json.loads((shop / ".code-intel/manifest.json").read_text())["be_commit_sha"]
    assert "prices.py:2" in answer["steps"][1] and "amount > 100" in answer["steps"][1]


def test_shared_caller_is_impact_for_both_proposed_changes(shop: Path):
    with KuzuAdapter(shop / ".code-intel/graph.db") as adapter:
        adapter.init_db(read_only=True)
        impacts = direct_callers(adapter, ["prices.py:tax:Function", "prices.py:discount_rate:Function"])
    assert [[call.name for call in group] for group in impacts] == [["checkout"], ["checkout"]]


def test_outline_preserves_expected_behavior_and_keeps_test_files_out_of_targets(shop: Path):
    issue = "Wrong discount_rate() on boundary orders\nOrders at 100 should receive the discount."
    answer = json.loads(_cli(shop, issue, "--json"))
    assert answer["targets"] and all(t["file"] == "prices.py" for t in answer["targets"])
    assert "Orders at 100 should receive the discount" in answer["steps"][1]


def test_no_match_does_not_invent_an_edit(shop: Path):
    answer = json.loads(_cli(shop, "no_such_identifier_1337", "--json"))
    assert answer["targets"] == answer["tests"] == answer["commands"] == answer["fixes"] == []
    assert "No matching function" in answer["steps"][0]


def test_history_never_reads_a_newer_fix_than_the_index(tmp_path: Path):
    from code_intel.tests.graph_fixture import write_repo

    root = write_repo(tmp_path, {"prices.py": "pass\n"})
    base = _commit(root, "Initial prices")
    (root / "manifest.json").write_text(json.dumps({"be_commit_sha": base}))
    (root / "prices.py").write_text("print(1)\n")
    _commit(root, "Fix discount tomorrow")
    fixes, note = past_fixes(root, root, ["prices.py"], set())
    assert not fixes and "HEAD" in note


def test_shell_metacharacters_do_not_become_suggested_commands():
    node = NodeInfo("bad", "test_bad", "Function", "tests/a;echo.py", 1, 1, True)
    tests, commands = _checks([SelectedTest(node, 1, "calls")], {})
    assert len(tests) == 1 and not commands


def test_mcp_is_opt_in_and_matches_cli(shop: Path):
    assert "plan" not in enabled_advanced_tools(shop, env={})
    assert enabled_advanced_tools(shop, env={"CODE_INTEL_TOOLS": "core,plan"}) == ["plan"]
    db = shop / ".code-intel/graph.db"
    cli_text = _cli(shop, "discount_rate")
    with KuzuAdapter(db) as adapter:
        adapter.init_db(read_only=True)
        mcp = FastMCP(name="test")
        assert register_advanced_tools(mcp, adapter, str(shop), enabled=["plan"], db_path=db) == ["plan"]
        out = asyncio.run(mcp.call_tool("plan", {"issue": "discount_rate"}))
        text = "".join(getattr(c, "text", "") for c in (out[0] if isinstance(out, tuple) else out))
        assert text == cli_text.strip()
        error = asyncio.run(mcp.call_tool("plan", {"issue": " "}))
        assert getattr(error, "isError", False)


def test_score_counts_boundary_overlap_once_and_keeps_added_tests_in_denominator():
    from eval.contextpack.plans import score

    task = {"task": "boundary", "base_commit": "same"}
    target = {"file": "prices.py", "name": "price", "start": 3, "end": 5}
    plan = {"targets": [target, dict(target, start=5, end=6, name="sale")], "tests": [{"file": "test_old.py"}]}
    gold = dict(
        task,
        hunks=[{"path": "prices.py", "start": 5, "end": 5}, {"path": "other.py", "start": 3, "end": 5}],
        funcs=["prices.py:price", "other.py:total"],
        files=["prices.py", "other.py"],
        test_files=["test_old.py", "test_added.py"],
    )
    metrics = score(dict(task, plan=plan), gold)["metrics"]
    assert metrics["precision@5"] == 2 / 5 and metrics["recall@5"] == 1 / 2
    assert metrics["test_recall"] == 1 / 2 and metrics["func@5"] == 0
    assert score(dict(task, error="TimeoutExpired"), gold)["metrics"]["recall@5"] == 0
    assert score(task, dict(gold, test_files=[]))["metrics"]["test_recall"] is None
    with pytest.raises(ValueError, match="Mismatched"):
        score(task, dict(gold, base_commit="different"))


def test_recent_unrelated_fix_does_not_hide_similar_older_change(tmp_path: Path):
    from code_intel.tests.graph_fixture import write_repo

    root = write_repo(tmp_path, {"prices.py": "price = 0\n"})
    first = _commit(root, "Fix discount_rate for large orders")
    for i in range(1, 5):
        (root / "prices.py").write_text(f"price = {i}\n")
        _commit(root, f"Fix tax calculation {i}")
    fixes, note = past_fixes(root, root, ["prices.py"], {"discount_rate"})
    assert not note and len(fixes) == 3
    assert fixes[0].sha == first and not fixes[1].matched_terms


def test_unknown_index_is_reported_as_mcp_error(shop: Path, tmp_path: Path):
    with KuzuAdapter(shop / ".code-intel/graph.db") as adapter:
        adapter.init_db(read_only=True)
        mcp = FastMCP(name="test")
        register_advanced_tools(mcp, adapter, str(shop), enabled=["plan"], db_path=tmp_path / "graph.db")
        error = asyncio.run(mcp.call_tool("plan", {"issue": "discount_rate"}))
        assert getattr(error, "isError", False)
        assert getattr(error, "structuredContent", {})["status"] == "index_missing"


def test_scoring_removes_only_the_declared_mount_and_preserves_constructors():
    from eval.contextpack.plans import score

    keys = {"task": "nested", "base_commit": "a"}
    gold = dict(
        keys,
        files=["frontend/a.ts"],
        funcs=["frontend/a.ts:Box.__init__"],
        test_files=["frontend/a.test.ts"],
        hunks=[{"path": "frontend/a.ts", "start": 5, "end": 5}],
    )
    target = {"file": "frontend/frontend/a.ts", "name": "Box", "start": 4, "end": 6}
    plan = {"targets": [target], "tests": [{"file": "frontend/frontend/a.test.ts"}]}
    assert score(dict(keys, plan=plan), gold)["metrics"]["file@5"] == 0
    metrics = score(dict(keys, plan=plan, mount="frontend/"), gold)["metrics"]
    assert metrics["func@5"] == 0
    assert metrics["file@5"] == metrics["test_recall"] == metrics["point@1"] == 1


def test_adjacent_js_suite_is_only_suggested_if_present(tmp_path: Path):
    from code_intel.contextpack.plan import _adjacent_tests

    file = tmp_path / "prices.test.ts"
    roots = {"frontend/": tmp_path}
    nodes = [NodeInfo("id", "total", "Function", "frontend/prices.ts", 1, 3, False)]
    assert not _adjacent_tests(roots, nodes)
    file.touch()
    (suggestion,) = _adjacent_tests(roots, nodes)
    assert suggestion.node_id == "frontend/prices.test.ts"
    assert suggestion.reason == "sibling filename only"
    _, commands = _checks([suggestion], roots)
    assert commands[0].startswith("npx vitest run prices.test.ts")


def test_outline_cites_the_named_setting_over_a_shared_boolean():
    from code_intel.contextpack.plan import Target, _decision

    target = Target("options", "options.ts", "apply", 14, 21, ("body",), ("true", "skipblank"), 0, [])
    step = _decision(target, iter(["if (options.verbose === true) { log(); }", "if (options.skipBlank) {", "    dropEmpty();"]))
    assert "options.ts:15" in step and "dropEmpty()" in step
    assert "verbose" not in step


def test_outline_does_not_guess_at_a_branch_in_a_long_function():
    from code_intel.contextpack.plan import Target, _decision

    target = Target("options", "options.ts", "apply", 14, 44, ("body",), ("true",), 0, [])
    assert not _decision(target, iter(["if (options.verbose === true) { log(); }"] * 31))
