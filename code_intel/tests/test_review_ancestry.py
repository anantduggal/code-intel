"""What a review keeps of git's answers about the history behind its base."""

from __future__ import annotations

import errno
import os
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


def test_one_blame_includes_every_separated_range(git_repo, monkeypatch) -> None:
    repo = git_repo("separated")
    repo.write("m.py", "".join(f"\nvalue_{i} = {i}\n" for i in range(32)))
    head = repo.commit("Write the values")
    lines = list(range(2, 65, 2))
    starts, ask = [], describe._git_out

    def noted(where, *args, **more):
        if args[0] == "blame":
            starts.append(args)
        return ask(where, *args, **more)

    monkeypatch.setattr(describe, "_git_out", noted)
    [reason] = why_of_lines(Ancestry(repo.path, head), "m.py", lines)
    assert reason.lines == lines
    assert len(starts) == 1


def test_many_ranges_are_bounded_in_both_blame_passes(git_repo, monkeypatch) -> None:
    repo = git_repo("bounded")
    repo.write("m.py", "".join(f"\nvalue_{i}={i}\n" for i in range(100)))
    fixed = repo.commit("Fix missing values (#7)")
    repo.write("m.py", "".join(f"\nvalue_{i} = {i}\n" for i in range(100)))
    formatted = repo.commit("style: run black")
    lines = list(range(2, 201, 2))
    starts: dict[bool, list[int]] = {False: [], True: []}
    budget = 410
    monkeypatch.setattr(describe, "_history_arg_budget", lambda: budget, raising=False)
    ask = describe.git

    def noted(where, *args, **more):
        if args[0] == "blame":
            if sum(len(os.fsencode(arg)) + 1 for arg in args) > budget:
                raise OSError(errno.E2BIG, "test argv limit")
            assert more["timeout"] <= 120
            starts["--ignore-rev" in args].extend(int(args[i + 1].split(",")[0]) for i, arg in enumerate(args) if arg == "-L")
        return ask(where, *args, **more)

    monkeypatch.setattr(describe, "git", noted)
    [reason] = why_of_lines(Ancestry(repo.path, formatted), "m.py", lines)
    assert (reason.sha, reason.past, reason.lines) == (fixed, [formatted], lines)
    assert starts[False] == starts[True] == lines


def test_many_commit_messages_share_the_argument_budget(repo, monkeypatch) -> None:
    head = repo.head()
    shas = {head, *(f"{i:040x}" for i in range(40))}
    budget = 410
    monkeypatch.setattr(describe, "_history_arg_budget", lambda: budget, raising=False)
    asked: list[str] = []
    ask = describe.git

    def noted(where, *args, **more):
        if args[:2] == ("show", "-s"):
            if sum(len(os.fsencode(arg)) + 1 for arg in args) > budget:
                raise OSError(errno.E2BIG, "test argv limit")
            asked.extend(args[4:])
        return ask(where, *args, **more)

    monkeypatch.setattr(describe, "git", noted)
    ancestry = Ancestry(repo.path, head)
    assert ancestry.commits(shas)[head].subject == "style: run black"
    assert asked == sorted(shas)
    assert ancestry.commits(shas).keys() == {head}
    assert asked == sorted(shas)


def test_grouped_requests_keep_their_own_formatting_commits(repo, monkeypatch) -> None:
    black = repo.head()
    repo.write("m.py", TWO.format("x  +  1", "x + 2"))
    ruff = repo.commit("style: run ruff")
    starts, ask = [], describe._git_out

    def noted(where, *args, **more):
        if args[0] == "blame":
            starts.append(args)
        return ask(where, *args, **more)

    monkeypatch.setattr(describe, "_git_out", noted)
    [first], [second] = describe.why_of_ranges(Ancestry(repo.path, ruff), [("m.py", [2]), ("m.py", [6])])
    assert first.sha == second.sha and first.subject == "Fix the sum, #7"
    assert first.past == sorted([black, ruff]) and second.past == [black]
    assert (first.lines, second.lines) == ([2], [6])
    assert starts[0].count("-L") == 2


def test_grouped_blame_counts_unknowns_only_as_each_scope_is_used(git_repo) -> None:
    repo = git_repo("cut")
    repo.write("m.py", "old = 1\nnew = 1\n")
    repo.commit("Start the file")
    repo.write("m.py", "old = 2\nnew = 1\n")
    boundary = repo.commit("Set the old value")
    repo.write("m.py", "old = 2\nnew = 3\n")
    head = repo.commit("Set the new value")
    (repo.path / ".git" / "shallow").write_text(boundary + "\n")
    unknown: set[tuple[str, int]] = set()
    answers = describe.why_of_ranges(Ancestry(repo.path, head), [("m.py", [2]), ("m.py", [1])], unknown=unknown)
    [known] = next(answers)
    assert (known.sha, known.lines, unknown) == (head, [2], set())
    assert next(answers) == [] and unknown == {("m.py", 1)}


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
