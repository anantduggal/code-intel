"""Commit provenance of inline comments read by build --enrich."""

from __future__ import annotations

import subprocess
import threading
from unittest.mock import Mock, patch

import pytest

from code_intel.blame import porcelain_owners
from code_intel.db import GraphStore
from code_intel.intent.comment_extractor import _records, extract_comments
from code_intel.intent.models import IntentRecord
from code_intel.intent.store import IntentStore

SOURCE = "# NOTE: a day has a fixed length here\nDAY = 86400\n# Include both endpoints\nCLOSED = True\n"


def comments(repo, *files: str) -> list[IntentRecord]:
    graph = Mock(spec=GraphStore)
    graph.query.return_value = []
    return _records(repo.path, graph, files)


def test_one_blame_per_file_keeps_the_owners_at_working_tree_line_numbers(git_repo) -> None:
    repo = git_repo()
    repo.write("clean.py", SOURCE)
    repo.write("dirty.py", SOURCE)
    repo.write("skip.py", "# noqa\n")
    original = repo.commit("Define the intervals")
    repo.write("dirty.py", SOURCE.replace("Include both endpoints", "Include the first endpoint"))
    revised = repo.commit("Clarify one endpoint")
    # HEAD has a committed note on line one. The new note at that position must have no owner.
    repo.write("dirty.py", "# Local convention\n# for this run only\nLOCAL = True\n" + (repo.path / "dirty.py").read_text())

    def expected(path: str, line: int, text: str, sha: str) -> IntentRecord:
        return IntentRecord(
            _id=f"comment:{path}:{line}",
            content=text,
            source_type="comment",
            commit_sha=sha,
            pr_number=None,
            author="",
            date="",
            file_paths=[path],
            symbol_ids=[],
            annotation_type="NOTE" if text.startswith("NOTE:") else "",
            raw_text=text,
        )

    graph = Mock(spec=GraphStore)
    graph.query.return_value = []
    store = Mock(spec=IntentStore)
    store.upsert_batch.side_effect = len
    with patch.object(subprocess, "Popen", wraps=subprocess.Popen) as starts:
        assert extract_comments(repo.path, graph, store, ["clean.py", "skip.py", "dirty.py"]) == 5

    store.upsert_batch.assert_called_once_with(
        [
            expected("clean.py", 1, "NOTE: a day has a fixed length here", original),
            expected("clean.py", 3, "Include both endpoints", original),
            expected("dirty.py", 1, "Local convention\nfor this run only", "0" * 40),
            expected("dirty.py", 4, "NOTE: a day has a fixed length here", original),
            expected("dirty.py", 6, "Include the first endpoint", revised),
        ]
    )
    blamed = [call.args[0][-1] for call in starts.call_args_list if "blame" in call.args[0]]
    assert sorted(blamed) == ["clean.py", "dirty.py"]


def test_a_slow_whole_file_blame_keeps_every_owner(git_repo, monkeypatch) -> None:
    repo = git_repo()
    repo.write("day.py", SOURCE)
    first = repo.commit("Define the interval")
    repo.write("day.py", SOURCE.replace("both endpoints", "the first endpoint"))
    second = repo.commit("Clarify the endpoint")
    communicate = subprocess.Popen.communicate

    def slow(proc, input=None, timeout=None):
        if "blame" in proc.args and timeout is not None:
            # Account for a long history walk without making the test wait two minutes.
            timeout = max(0, timeout - 121)
        return communicate(proc, input, timeout)

    monkeypatch.setattr(subprocess.Popen, "communicate", slow)
    assert [record.commit_sha for record in comments(repo, "day.py")] == [first, second]


def test_an_author_and_line_outside_utf8_do_not_hide_the_following_owner() -> None:
    first, second = b"a" * 40, b"b" * 40
    raw = first + b" 4 1 1\nauthor Andr\xe9\n\t# Caf\xe9\n" + second + b" 1 2 1\n\t# Tea\n"
    assert porcelain_owners(raw) == [(first.decode(), 1), (second.decode(), 2)]


def test_a_latin_1_source_keeps_its_comments_and_owners(git_repo) -> None:
    repo = git_repo()
    repo.write("cafe.py", "").write_bytes("# coding: latin-1\nx = 1\n# Un café\nx += 1\n# Deux cafés\n".encode("latin-1"))
    original = repo.commit("Count the cups")
    records = comments(repo, "cafe.py")
    assert [(r.raw_text, r.commit_sha) for r in records[-2:]] == [("Un café", original), ("Deux cafés", original)]


def test_parallel_files_keep_input_order_when_the_first_finishes_late(git_repo, monkeypatch) -> None:
    repo = git_repo()
    paths = [f"plan_{n}.py" for n in reversed(range(12))]
    for path in paths:
        repo.write(path, SOURCE)
    original = repo.commit("Define the plans")
    second = threading.Event()
    communicate = subprocess.Popen.communicate

    def reordered(proc, *args, **kwargs):
        # Process registration is serialized. The git walks run concurrently after registration.
        if "blame" in proc.args and proc.args[-1] == paths[0]:
            assert second.wait(5), "files did not overlap"
        result = communicate(proc, *args, **kwargs)
        if "blame" in proc.args and proc.args[-1] == paths[1]:
            second.set()
        return result

    monkeypatch.setattr(subprocess.Popen, "communicate", reordered)
    assert [(r._id, r.commit_sha) for r in comments(repo, *paths)] == [
        (f"comment:{path}:{line}", original) for path in paths for line in (1, 3)
    ]


def test_a_file_shortened_during_blame_does_not_give_a_comment_the_wrong_owner(git_repo, monkeypatch) -> None:
    repo = git_repo()
    repo.write("day.py", SOURCE)
    repo.write("week.py", SOURCE)
    original = repo.commit("Define intervals")
    repo.write("day.py", "# Local convention\nLOCAL = True\n" + SOURCE)
    launch = subprocess.Popen

    def shorten(argv, **kwargs):
        if "blame" in argv and argv[-1] == "day.py":
            repo.write("day.py", SOURCE.splitlines()[0] + "\n")
        return launch(argv, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", shorten)
    local, shifted, last, first_week, last_week = comments(repo, "day.py", "week.py")
    assert local.commit_sha == "0" * 40
    assert shifted.commit_sha == last.commit_sha == first_week.commit_sha == last_week.commit_sha == original


def test_renamed_and_untracked_files_with_the_same_text_have_different_history(git_repo) -> None:
    repo = git_repo()
    repo.write("old.py", SOURCE)
    original = repo.commit("Define the interval")
    repo.move("old.py", "new name.py")
    repo.commit("Rename the file")
    repo.write("copy.py", SOURCE)
    records = comments(repo, "old.py", "new name.py", "copy.py")
    assert [(r._id, r.commit_sha) for r in records] == [
        ("comment:new name.py:1", original),
        ("comment:new name.py:3", original),
        ("comment:copy.py:1", ""),
        ("comment:copy.py:3", ""),
    ]


@pytest.mark.parametrize("flag", ["--skip-worktree", "--assume-unchanged"])
def test_a_hidden_edit_on_disk_has_no_commit(git_repo, flag) -> None:
    repo = git_repo()
    repo.write("day.py", SOURCE)
    original = repo.commit("Define the interval")
    repo.git("update-index", flag, "day.py")
    repo.write("day.py", SOURCE.replace("Include both endpoints", "Only include the last endpoint"))
    first, changed = comments(repo, "day.py")
    assert first.commit_sha == original
    assert changed.raw_text == "Only include the last endpoint"
    assert changed.commit_sha == "0" * 40


def test_a_failed_file_read_skips_the_file_and_missing_git_keeps_the_comments(git_repo, monkeypatch) -> None:
    repo = git_repo()
    repo.write("day.py", SOURCE)
    repo.commit("Define the interval")
    monkeypatch.setenv("PATH", "")
    records = comments(repo, "missing.py", "day.py")
    assert [(r.raw_text, r.commit_sha) for r in records] == [("NOTE: a day has a fixed length here", ""), ("Include both endpoints", "")]
