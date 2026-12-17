"""The rules for reading pull requests through ``gh``: what each fetch asks for, how it degrades, and how the JSON is read.

``gh`` itself is never run: ``subprocess.run`` is replaced by a stand-in that records the command.
"""

from __future__ import annotations

import json
import logging
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from code_intel.intent import pull_requests
from code_intel.intent.pull_requests import author_login, fetch_pr_details, merged_pr_numbers, pr_comments, pr_file_paths

REPO = Path("/repo")


@pytest.fixture()
def gh(monkeypatch):
    """Answers ``gh`` with ``gh.stdout``, or raises ``gh.error``; each call's command and options land in ``gh.calls``."""

    state = SimpleNamespace(stdout="[]", error=None, calls=[])

    def run(cmd, **kwargs):
        state.calls.append((cmd, kwargs))
        if state.error is not None:
            raise state.error
        return subprocess.CompletedProcess(cmd, 0, state.stdout, "")

    monkeypatch.setattr(pull_requests.subprocess, "run", run)
    return state


# -- gh pr list --------------------------------------------------------------------------------------------------


def test_merged_prs_are_keyed_by_merge_commit(gh):
    gh.stdout = json.dumps(
        [
            {"number": 7, "mergeCommit": {"oid": "aaa"}},
            {"number": 8, "mergeCommit": {"oid": "bbb"}},
            {"number": 9, "mergeCommit": None},
            {"number": 10, "mergeCommit": {"oid": ""}},
            {"number": 11, "mergeCommit": "ccc"},
            {"number": 12},
        ]
    )
    assert merged_pr_numbers(REPO, 50) == {"aaa": 7, "bbb": 8}
    ((cmd, options),) = gh.calls
    assert cmd == ["gh", "pr", "list", "--state", "merged", "--limit", "50", "--json", "number,mergeCommit"]
    assert options == {"cwd": REPO, "capture_output": True, "text": True, "check": True}


@pytest.mark.parametrize(
    ("error", "stdout", "warning"),
    [
        (FileNotFoundError("gh"), "", "gh CLI not found; skipping PR enrichment"),
        (subprocess.CalledProcessError(4, ["gh"]), "", "gh pr list failed (exit 4); skipping PR enrichment"),
        (None, "not json", "Failed to parse gh pr list JSON output"),
    ],
)
def test_merged_prs_are_empty_with_a_warning_when_gh_cannot_answer(gh, caplog, error, stdout, warning):
    gh.error, gh.stdout = error, stdout
    with caplog.at_level(logging.WARNING, logger="code_intel.intent.pull_requests"):
        assert merged_pr_numbers(REPO, 5) == {}
    assert [r.getMessage() for r in caplog.records] == [warning]


# -- gh pr view --------------------------------------------------------------------------------------------------


def test_pr_details_ask_for_every_field_the_readers_use(gh):
    gh.stdout = json.dumps({"title": "Fix cache", "files": []})
    assert fetch_pr_details(REPO, 42) == {"title": "Fix cache", "files": []}
    ((cmd, options),) = gh.calls
    assert cmd == ["gh", "pr", "view", "42", "--json", "body,comments,reviews,labels,title,author,mergedAt,files"]
    assert options["cwd"] == REPO and options["check"] is True


@pytest.mark.parametrize(
    ("error", "stdout", "warning"),
    [
        (FileNotFoundError(2, "No such file"), "", "Failed to fetch PR #42: [Errno 2] No such file"),
        (subprocess.CalledProcessError(1, ["gh"]), "", "Failed to fetch PR #42: Command '['gh']' returned non-zero exit status 1."),
        (None, "{", "Failed to parse gh pr view JSON for PR #42"),
    ],
)
def test_pr_details_are_none_with_a_warning_when_gh_cannot_answer(gh, caplog, error, stdout, warning):
    gh.error, gh.stdout = error, stdout
    with caplog.at_level(logging.WARNING, logger="code_intel.intent.pull_requests"):
        assert fetch_pr_details(REPO, 42) is None
    assert [r.getMessage() for r in caplog.records] == [warning]


# -- reading the JSON --------------------------------------------------------------------------------------------


def test_a_file_is_its_path_else_its_filename():
    files = [{"path": "a.py"}, {"filename": "b.ts"}, {"path": "", "filename": "c.py"}, {"path": "d.py", "filename": "x"}]
    assert pr_file_paths({"files": files}) == ["a.py", "b.ts", "c.py", "d.py"]


def test_files_without_a_name_or_not_objects_are_left_out():
    assert pr_file_paths({"files": [{}, {"path": None}, "e.py", 3, {"path": 5}]}) == ["5"]
    assert pr_file_paths({"files": "a.py"}) == []
    assert pr_file_paths({"files": 3}) == []
    assert pr_file_paths({}) == []


def test_comments_come_before_reviews_and_non_objects_are_left_out():
    pr = {"reviews": [{"body": "r1"}, "x"], "comments": [{"body": "c1"}, None, {"body": "c2"}]}
    assert [item["body"] for item in pr_comments(pr)] == ["c1", "c2", "r1"]
    assert list(pr_comments({"comments": "hi", "reviews": None})) == []


@pytest.mark.parametrize(
    ("item", "login"),
    [({"author": {"login": "alice"}}, "alice"), ({"author": {"login": 3}}, "3"), ({"author": {}}, ""), ({"author": "bob"}, ""), ({}, "")],
)
def test_an_author_is_their_login_as_text(item, login):
    assert author_login(item) == login
