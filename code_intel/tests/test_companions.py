"""Staged suggestions use only Git history and paths present in the index."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.companions.history import history
from code_intel.companions.ranking import Change, rank


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    for name in ("src/orders.py", "docs/orders.md", "data/tax table.csv", "unused.txt"):
        repo.write(name, "old")
    repo.commit("initial tree")
    repo.write("src/orders.py", "new")
    repo.write("data/tax table.csv", "new")
    repo.commit("update taxes")
    return repo


def test_staged_source_points_to_past_companion_and_name_only_doc(shop):
    shop.write("src/orders.py", "edited")
    shop.git("add", "src/orders.py")
    shop.write("unused.txt", "unstaged")
    before = shop.git("status", "--porcelain")
    result = CliRunner().invoke(cli, ["companions", "--repo", str(shop.path / "src"), "--json"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["seeds"] == ["src/orders.py"]
    assert data["suggestions"] == [
        {"path": "docs/orders.md", "sources": [], "together": 0, "example": None, "same_name": ["src/orders.py"]},
        {"path": "data/tax table.csv", "sources": ["src/orders.py"], "together": 1, "example": shop.head(), "same_name": []},
    ]
    assert before == shop.git("status", "--porcelain")


def test_deleted_and_already_staged_paths_are_never_suggestions(shop):
    shop.remove("docs/orders.md")
    shop.write("data/tax table.csv", "staged")
    shop.git("add", "data/tax table.csv")
    result = CliRunner().invoke(cli, ["companions", "--repo", str(shop.path), "src/orders.py"])
    assert result.exit_code == 0
    assert "No matching files" in result.output


def test_named_paths_work_with_empty_index_diff_and_show_inspectable_example(shop):
    result = CliRunner().invoke(cli, ["companions", "--repo", str(shop.path), "data/tax table.csv", "--limit", "1"])
    assert result.exit_code == 0
    assert "src/orders.py" in result.output
    assert f"git show --stat {shop.head()[:12]}" in result.output


def test_empty_staging_area_explains_next_step(shop):
    result = CliRunner().invoke(cli, ["companions", "--repo", str(shop.path)])
    assert result.exit_code == 0
    assert "No staged changes" in result.output


def test_unknown_path_is_a_usage_error(shop):
    result = CliRunner().invoke(cli, ["companions", "--repo", str(shop.path), "unknown"])
    assert result.exit_code == 2
    assert "Unknown repository-relative path" in result.output


def test_unborn_branch_has_no_history(git_repo):
    repo = git_repo("shop")
    repo.write("cart.py", "code")
    repo.git("add", "cart.py")
    result = CliRunner().invoke(cli, ["companions", "--repo", str(repo.path)])
    assert result.exit_code == 0, result.output
    assert "no commits yet" in result.output


def test_non_repository_has_clean_error(tmp_path):
    result = CliRunner().invoke(cli, ["companions", "--repo", str(tmp_path)])
    assert result.exit_code == 1
    assert "Error: git" in result.output


def test_history_preserves_empty_commits_and_unusual_names(shop):
    shop.commit("empty")
    name = "docs/returns\nnotes\t✓.md"
    shop.write(name, "text")
    shop.commit("another")
    rows = history(shop.path, shop.head())
    assert [r.paths for r in rows] == [{name}, set(), {"src/orders.py", "data/tax table.csv"}, set()]


def test_each_diff_counts_once_and_bulk_edits_are_ignored():
    seeds = {"a", "b"}
    small = Change("small", frozenset({"a", "b", "c"}))
    bulk = Change("bulk", frozenset("abcdefghijklmnopqrstu"))
    rows = rank(seeds, {"a", "b", "c", "d"}, [bulk, small])
    assert [(r.path, r.together, r.sources, r.example) for r in rows] == [("c", 1, ["a", "b"], "small")]


def test_common_filenames_dont_generate_weak_suggestions():
    assert rank({"shop/index.ts"}, {f"dir{i}/index.ts" for i in range(9)}, []) == []


def test_name_matches_normalize_test_prefix_and_suffix():
    assert [r.path for r in rank({"order-items.py"}, {"test_order_items.py", "order_items_test.go"}, [])] == [
        "order_items_test.go",
        "test_order_items.py",
    ]


def test_minimum_shared_count_filters_before_the_result_limit(shop):
    shop.write("src/orders.py", "again")
    shop.write("data/tax table.csv", "again")
    shop.commit("adjust taxes again")
    result = CliRunner().invoke(cli, ["companions", "--repo", str(shop.path), "--limit", "1", "--min-shared", "2", "src/orders.py"])
    assert result.exit_code == 0
    assert "2 shared changes" in result.output
    assert "tax table.csv" in result.output
    assert "docs/orders.md" not in result.output


def test_merge_counts_as_one_change_relative_to_first_parent(shop):
    shop.git("checkout", "-qb", "guide")
    shop.write("docs/orders.md", "one")
    shop.commit("guide")
    shop.write("docs/orders.md", "two")
    shop.commit("clarify")
    shop.git("checkout", "-q", "main")
    shop.git("merge", "--no-ff", "guide", "-m", "merge guide")
    rows = history(shop.path, shop.head())
    assert len(rows) == 3
    assert rows[0].paths == {"docs/orders.md"}
    assert rows[1].paths == {"src/orders.py", "data/tax table.csv"}
