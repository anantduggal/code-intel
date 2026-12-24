"""What a review keeps of git's answers about the history behind its base."""

from __future__ import annotations

import subprocess
from concurrent.futures import ThreadPoolExecutor

import pytest

from code_intel.review import describe
from code_intel.review.describe import Ancestry, why_of_lines
from code_intel.review.sources import read_text

TWO = "def a(x):\n    return {}\n\n\ndef b(x):\n    return {}\n"


@pytest.fixture
def repo(git_repo):
    made = git_repo("two")
    made.write("m.py", TWO.format("x+1", "x+2"))
    made.commit("Fix the sum, #7")
    made.write("m.py", TWO.format("x + 1", "x + 2"))
    made.commit("style: run black")
    return made


def test_a_formatting_commit_is_looked_past_for_each_function(repo) -> None:
    ancestry, black = Ancestry(repo.path, repo.head()), repo.head()
    for line in (2, 6):
        [reason] = why_of_lines(ancestry, "m.py", [line])
        assert (reason.subject, reason.past) == ("Fix the sum, #7", [black])
    assert ancestry.listed == frozenset()
    [plain] = why_of_lines(ancestry, "m.py", [2], look_past_formatting=False)
    assert plain.sha == black


@pytest.mark.parametrize("end", ["", "\n"])
def test_a_block_behind_the_end_of_the_file_takes_no_other_with_it(repo, end) -> None:
    repo.write("m.py", TWO.format("x + 1", "x + 2").rstrip("\n") + end)
    ancestry = Ancestry(repo.path, repo.commit("the end"))
    assert sorted(ln for r in why_of_lines(ancestry, "m.py", [2, 6, 900]) for ln in r.lines) == [2, 6]
    assert why_of_lines(ancestry, "m.py", [7, 900]) == [] == why_of_lines(ancestry, "gone.py", [1])


def test_a_commit_has_its_message_and_its_date(repo) -> None:
    head, first = repo.head(), subprocess.run(
        ["git", "rev-list", "--max-parents=0", "HEAD"], cwd=repo.path, capture_output=True, text=True, check=True
    ).stdout.strip()  # fmt: skip
    said = Ancestry(repo.path, head).commits([head, first, "0" * 40])
    assert {sha: commit.subject for sha, commit in said.items()} == {head: "style: run black", first: "Fix the sum, #7"}
    day = subprocess.run(["git", "show", "-s", "--format=%cs %ct", head], cwd=repo.path, capture_output=True, text=True, check=True).stdout
    assert f"{said[head].day} {said[head].time:.0f}\n" == day


def _git(repo, *args: str, stdin: str | None = None) -> str:
    return subprocess.run(["git", *args], cwd=repo.path, input=stdin, capture_output=True, text=True, check=True).stdout.strip()


def test_a_commit_without_a_message_or_without_a_date_is_an_author_too(repo) -> None:
    repo.write("m.py", TWO.format("x + 3", "x + 2"))
    _git(repo, "add", "-A")
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-q", "--allow-empty-message", "-m", "")
    silent = repo.head()
    repo.write("m.py", TWO.format("x + 3", "x + 4"))
    dated = repo.commit("Add four, #8")
    raw = "".join(line for line in _git(repo, "cat-file", "commit", dated).splitlines(keepends=True) if not line.startswith("committer "))
    undated = _git(repo, "hash-object", "-t", "commit", "-w", "--stdin", "--literally", stdin=raw)
    ancestry = Ancestry(repo.path, undated)
    [none] = why_of_lines(ancestry, "m.py", [2])
    assert (none.sha, none.subject, bool(none.day)) == (silent, "", True)
    [old] = why_of_lines(ancestry, "m.py", [6])
    assert (old.sha, old.subject, old.time) == (undated, "Add four, #8", 0)


def test_a_file_with_a_line_break_in_its_name_has_authors(repo) -> None:
    repo.write("a\nb.py", "x = 1\n")
    repo.write("c\nd/e.py", "x = 1\n")
    head = repo.commit("Add one, #9")
    assert read_text(repo.path, head, "c\nd") is None is read_text(repo.path, head, "no\nfile")
    assert read_text(repo.path, head, "a\nb.py") == "x = 1\n"
    assert [r.sha for r in why_of_lines(Ancestry(repo.path, head), "a\nb.py", [1])] == [head]


def test_checks_side_by_side_ask_once(repo, monkeypatch) -> None:
    asked, ask = [], describe._git_out

    def noted(where, *args, **more):
        asked.append(args)
        return ask(where, *args, **more)

    monkeypatch.setattr(describe, "_git_out", noted)
    ancestry, head = Ancestry(repo.path, repo.head()), repo.head()
    with ThreadPoolExecutor(8) as pool:
        said = list(pool.map(lambda _: (ancestry.commits([head]), ancestry.listed, ancestry.cut), range(32)))
    assert len(asked) == 3 and all(each == said[0] for each in said)
