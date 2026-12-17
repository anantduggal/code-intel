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


def test_only_staged_hunks_and_committed_candidates_influence_identifier_matches(git_repo):
    repo = git_repo()
    name = "docs/tax\nrate\t✓.md"
    repo.write(name, "calculate_rate old_price\n")
    repo.write("distractor.py", "worktree_only\n")
    repo.write("src/bill.py", "old_price\n")
    repo.commit("base")
    repo.write("src/bill.py", "calculate_rate calculate_rate\n")
    repo.git("add", "src/bill.py")
    repo.write("src/bill.py", "worktree_only\n")
    repo.write(name, "unrelated\n")
    repo.write("new.py", "calculate_rate\n")
    before = repo.git("status", "--porcelain")
    args = ["companions", "--repo", str(repo.path / "src"), "--identifiers"]
    result = CliRunner().invoke(cli, [*args, "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["suggestions"] == [
        {"path": name, "identifier_matches": 2, "sources": [], "together": 0, "example": None, "same_name": []}
    ]
    assert "calculate_rate" not in result.output
    assert "Shared identifiers in staged edits: 2" in CliRunner().invoke(cli, args).output
    assert repo.git("status", "--porcelain") == before


def test_a_promoted_fourth_choice_keeps_its_history_evidence(git_repo):
    repo = git_repo()
    for path in ("a", "b", "c", "d", "seed"):
        repo.write(path, "old")
    repo.commit("base")
    for path in ("a", "b", "c", "d", "seed"):
        repo.write(path, "identifier" if path == "d" else "new")
    example = repo.commit("edit all")
    repo.write("seed", "identifier")
    repo.git("add", "seed")
    args = ["companions", "--repo", str(repo.path), "--json"]
    runner = CliRunner()
    original = json.loads(runner.invoke(cli, args).output)["suggestions"]
    mixed = json.loads(runner.invoke(cli, [*args, "--identifiers"]).output)["suggestions"]
    assert [row["path"] for row in original] == ["a", "b", "c"]
    assert [row["path"] for row in mixed] == ["a", "b", "d"]
    assert mixed[2]["example"] == example
    assert mixed[2]["identifier_matches"] == 1


def test_history_third_choice_survives_agreement_and_duplicates():
    from code_intel.companions.identifiers import combine

    assert combine(["a", "b", "c"], ["d", "e", "c"]) == ["a", "b", "c"]
    assert combine(["a", "b", "c"], ["b", "a", "d"]) == ["a", "b", "d"]
    assert combine(["a", "b", "c"], []) == ["a", "b", "c"]
    assert combine([], ["d", "e", "f"]) == ["d", "e", "f"]


@pytest.mark.parametrize("options", [["src/orders.py"], ["--limit", "4"], ["--min-shared", "1"]])
def test_identifier_mode_explains_incompatible_options(shop, options):
    result = CliRunner().invoke(cli, ["companions", "--repo", str(shop.path), "--identifiers", *options])
    assert result.exit_code == 2
    assert "--identifiers requires staged edits" in result.output


def test_identifier_scan_skips_non_text_and_oversized_blobs_and_batches_by_size(git_repo, monkeypatch):
    from code_intel.companions import identifiers

    repo = git_repo()
    repo.write("binary", "unique_word\0")
    repo.write("large", "unique_word " + " " * 1_000_000)
    repo.write("aaa", "unique_word")
    repo.write("zzz", "unique_word")
    (repo.path / "link").symlink_to("unique_word")
    head = repo.commit("base")
    repo.write("new", "unique_word")
    repo.git("add", "new")
    monkeypatch.setattr(identifiers, "_BATCH_BYTES", 12)
    assert identifiers.identifier_matches(repo.path, head, {"aaa", "zzz", "binary", "large", "link"}) == {"aaa": 1, "zzz": 1}


def test_only_uncommon_words_in_visible_hunks_and_their_function_headers_count(git_repo):
    from code_intel.companions.identifiers import identifier_matches

    repo = git_repo()
    repo.write("visible_name.py", "def function_name():\n    x = 1\n    y = 2\n")
    repo.write("hidden", "function_name\n")
    repo.write("other", "visible_name hidden_only tiny\n")
    common = {f"file{i}" for i in range(33)}
    for path in common:
        repo.write(path, "common_word")
    parent = repo.commit("base")
    repo.write("visible_name.py", "def function_name():\n    x = 1\n    y = common_word + tiny\n")
    repo.write("hidden", "hidden_only\n")
    commit = repo.commit("two edits")
    result = identifier_matches(repo.path, parent, common | {"hidden", "other"}, edit=(commit, ["visible_name.py"]))
    assert result == {"hidden": 1}
