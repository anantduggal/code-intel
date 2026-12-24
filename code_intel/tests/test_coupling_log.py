"""How change coupling reads git history: the log format, one rule per test, then the git call on a real repository."""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

import pytest

import pipeline.coupling
from pipeline.coupling import BuildHistory, _CommitRecord, _parse_git_log

DATE = "2026-01-02T03:04:05+00:00"


def head(sha: str, date: str = DATE, author: str = "Ada") -> str:
    return f"COMMIT\x00{sha}\x00{date}\x00{author}"


@pytest.fixture()
def parse_log(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Read ``text`` as if git log had printed it; each call to git is kept in ``.calls`` as (command, keywords)."""
    calls: list[tuple[list[str], dict]] = []

    def fake_run(cmd, **kwargs):
        calls.append((list(cmd), kwargs))
        return subprocess.CompletedProcess(cmd, 0, stdout=reader.text, stderr="")

    def reader(text: str) -> list[_CommitRecord]:
        reader.text = text
        return _parse_git_log(tmp_path, 7)

    reader.calls = calls
    monkeypatch.setattr(pipeline.coupling.subprocess, "run", fake_run)
    return reader


# ---------------------------------------------------------------------------------------------------- the format


def test_each_commit_keeps_its_python_files_and_counts_all_of_them(parse_log) -> None:
    # bin/happy has no ending: it may be a program in Python, which the graph knows
    text = "\n".join([head("a1"), "", "pkg/core.py", "README.md", "bin/happy", "pkg/util.py", head("b2", author="Bo"), "", "setup.cfg"])
    assert parse_log(text) == [
        _CommitRecord("a1", "2026-01-02T03:04:05+00:00", "Ada", ["pkg/core.py", "bin/happy", "pkg/util.py"], 4),
        _CommitRecord("b2", "2026-01-02T03:04:05+00:00", "Bo", [], 1),
    ]


def test_commits_keep_the_order_git_printed(parse_log) -> None:
    assert [c.sha for c in parse_log("\n".join([head("new"), "a.py", head("mid"), head("old"), "b.py"]))] == ["new", "mid", "old"]


def test_file_lines_are_stripped_and_blank_lines_skipped(parse_log) -> None:
    text = "\n".join([head("a1"), "   ", "  spaced.py  ", "\t", "x.txt "])
    assert parse_log(text) == [_CommitRecord("a1", "2026-01-02T03:04:05+00:00", "Ada", ["spaced.py"], 2)]


def test_a_commit_without_files_is_kept(parse_log) -> None:
    assert parse_log(head("e0")) == [_CommitRecord("e0", "2026-01-02T03:04:05+00:00", "Ada", [], 0)]


def test_lines_before_the_first_commit_are_dropped(parse_log) -> None:
    assert parse_log("stray.py\n\n" + head("a1") + "\nreal.py") == [_CommitRecord("a1", "2026-01-02T03:04:05+00:00", "Ada", ["real.py"], 1)]


def test_a_commit_with_an_empty_sha_is_dropped_with_its_files(parse_log) -> None:
    text = "\n".join([head("a1"), "a.py", "COMMIT\x00\x00d\x00x", "lost.py", head("c3"), "c.py"])
    assert [(c.sha, c.files) for c in parse_log(text)] == [("a1", ["a.py"]), ("c3", ["c.py"])]


def test_missing_fields_read_as_empty(parse_log) -> None:
    assert parse_log("COMMIT\x00s1\nf.py") == [_CommitRecord("s1", "", "", ["f.py"], 1)]


def test_only_a_line_that_starts_with_the_marker_opens_a_commit(parse_log) -> None:
    text = "\n".join([head("a1"), " COMMIT\x00x\x00y\x00z", "notes/COMMIT.py"])
    assert parse_log(text) == [_CommitRecord("a1", "2026-01-02T03:04:05+00:00", "Ada", ["COMMIT\x00x\x00y\x00z", "notes/COMMIT.py"], 2)]


def test_commits_keep_the_order_git_printed_even_when_their_dates_do_not(parse_log) -> None:
    text = "\n".join(
        [
            head("new", date="2026-01-01T00:00:00+00:00"),
            head("mid", date="2026-03-01T00:00:00+00:00"),
            head("old", date="2026-02-01T00:00:00+00:00"),
        ]
    )
    assert [c.sha for c in parse_log(text)] == ["new", "mid", "old"]


def test_files_keep_the_order_git_printed_and_repeats_count(parse_log) -> None:
    assert parse_log("\n".join([head("a1"), "z.py", "a.py", "a.py"])) == [_CommitRecord("a1", DATE, "Ada", ["z.py", "a.py", "a.py"], 3)]


def test_of_names_with_an_ending_only_dot_py_is_kept(parse_log) -> None:
    text = "\n".join([head("a1"), "a.pyi", "b.pyc", "c.pyx", "d.py.bak", "E.PY", "f.py"])
    assert parse_log(text) == [_CommitRecord("a1", DATE, "Ada", ["f.py"], 6)]


def test_a_file_whose_name_starts_with_commit_is_a_file(parse_log) -> None:
    text = "\n".join([head("a1"), "COMMITTERS", "COMMIT.py", "b.py"])
    assert parse_log(text) == [_CommitRecord("a1", DATE, "Ada", ["COMMITTERS", "COMMIT.py", "b.py"], 3)]


def test_windows_line_ends_are_read(parse_log) -> None:
    assert parse_log("\r\n".join([head("a1"), "a.py", ""])) == [_CommitRecord("a1", DATE, "Ada", ["a.py"], 1)]


def test_fields_are_kept_as_printed(parse_log) -> None:
    assert parse_log("COMMIT\x00 s \x00 d \x00 Ada \nf.py\nCOMMIT\x00 \x00d\x00a") == [
        _CommitRecord(" s ", " d ", " Ada ", ["f.py"], 1),
        _CommitRecord(" ", "d", "a", [], 0),
    ]


def test_history_counts_even_empty_bot_commits_but_requires_a_complete_chain(tmp_path: Path) -> None:
    raw = "\n".join(f"{head(str(i), author='dependabot')}\x00{i - 1}\x00{1000 + i}" for i in range(101, -1, -1))
    records = pipeline.coupling.parse_log(raw)
    history = BuildHistory("101", records)
    assert records[0].committed == 1101
    assert history.distance_from(tmp_path, "1") == 100
    assert history.distance_from(tmp_path, "0") == 101
    assert history.distance_from(tmp_path, "-1") is None  # outside the log, even if the parent is named
    assert BuildHistory("moved", records).distance_from(tmp_path, "0") is None
    assert BuildHistory("101", [records[0], *records[2:]]).distance_from(tmp_path, "0") is None


def test_an_indented_marker_before_the_first_commit_opens_nothing(parse_log) -> None:
    assert parse_log(" " + head("a1") + "\na.py") == []


def test_no_output_is_no_commits(parse_log) -> None:
    assert parse_log("") == []


# ---------------------------------------------------------------------------------------------------- the git call


def git(repo: Path, *args: str, date: str | None = None) -> None:
    env = {"GIT_AUTHOR_NAME": "Ada", "GIT_AUTHOR_EMAIL": "a@x"}  # the suite's conftest sets another author
    env |= {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}
    subprocess.run(
        ["git", "-c", "user.name=Ada", "-c", "user.email=a@x", *args], cwd=repo, check=True, capture_output=True, env={**os.environ, **env}
    )


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    for i, files in enumerate([["app/a.py", "README.md"], ["app/b.py"], ["app/a.py", "app/b.py", "docs/x.md"]]):
        for f in files:
            (tmp_path / f).parent.mkdir(parents=True, exist_ok=True)
            (tmp_path / f).write_text(f"{i}\n")
        git(tmp_path, "add", "-A")
        git(tmp_path, "commit", "-q", "-m", f"c{i}", date=f"2026-01-0{i + 1}T00:00:00+02:00")
    return tmp_path


def test_the_log_is_read_newest_first_with_strict_iso_dates_and_authors(repo: Path) -> None:
    commits = _parse_git_log(repo, 10)
    assert [(c.files, c.total_file_count, c.author) for c in commits] == [
        (["app/a.py", "app/b.py"], 3, "Ada"),
        (["app/b.py"], 1, "Ada"),
        (["app/a.py"], 2, "Ada"),
    ]
    assert commits[-1].date == "2026-01-01T00:00:00+02:00"
    assert all(len(c.sha) == 40 for c in commits)


def test_the_commit_cap_keeps_the_newest(repo: Path) -> None:
    assert [c.files for c in _parse_git_log(repo, 1)] == [["app/a.py", "app/b.py"]]


def test_merges_are_left_out(repo: Path) -> None:
    git(repo, "checkout", "-q", "-b", "side", "HEAD~1")
    (repo / "app" / "c.py").write_text("c\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "side")
    git(repo, "checkout", "-q", "main")
    git(repo, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    commits = _parse_git_log(repo, 10)
    assert [c.files for c in commits][:2] == [["app/c.py"], ["app/a.py", "app/b.py"]]
    merge = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
    assert BuildHistory(merge, commits).distance_from(repo, commits[-1].sha) is None


def test_paths_are_relative_to_a_sub_folder(repo: Path) -> None:
    assert [c.files for c in _parse_git_log(repo / "app", 10)] == [["a.py", "b.py"], ["b.py"], ["a.py"]]


@pytest.mark.parametrize("where", ["not-a-repository", "missing"])
def test_a_failed_git_call_reads_no_commits_and_warns_once_naming_the_folder(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, where: str
) -> None:
    folder = tmp_path if where == "not-a-repository" else tmp_path / "missing"
    with caplog.at_level(logging.DEBUG, logger="pipeline.coupling"):
        assert _parse_git_log(folder, 10) == []
    assert [(r.levelname, r.getMessage()) for r in caplog.records] == [
        ("WARNING", f"Failed to run git log in {folder}; skipping coupling detection")
    ]


def test_a_path_that_is_a_file_is_not_caught(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("")
    with pytest.raises(NotADirectoryError):  # today's behaviour, pinned so that changing it is a decision
        _parse_git_log(tmp_path / "f.txt", 10)


def test_git_is_asked_for_that_format_without_merges_relative_and_capped(parse_log, tmp_path: Path) -> None:
    parse_log("")
    assert parse_log.calls == [
        (
            ["git", "log", "--no-merges", "--format=COMMIT%x00%H%x00%aI%x00%aN%x00%P%x00%ct", "--name-only", "-M100%", "--relative", "-n7"],
            {"cwd": tmp_path, "capture_output": True, "text": True, "check": True},
        )
    ]
