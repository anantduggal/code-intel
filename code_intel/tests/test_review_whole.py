"""A long change is read whole: in one question where the model can hold it, else in parts, and nothing a person wrote is left out."""

from __future__ import annotations

import json
import re
import threading
import tomllib
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import backend, crosscheck, engine, llm, whole
from code_intel.review.issues import Cite, Issue, as_said
from code_intel.review.linemap import parse_unified
from code_intel.review.llm import diff_text, issues_pass
from code_intel.review.price import load_prices
from code_intel.review.render import render_answer
from code_intel.review.whole import about, cut_file, patches, side_by_side, split

SIZE = 1_000  # a small model, so that a small change is a long one


def _module(name: str, lines: int = 40) -> str:
    return "".join(f"def {name}_{n}(x):\n    y = x + {n}\n    return y * {n}\n\n\n" for n in range(lines // 5))


@pytest.fixture
def long_change(git_repo):
    """Five modules, each longer than half a part, and one that calls into another."""
    repo = git_repo("long")
    for name in "abcde":
        repo.write(f"pkg/{name}.py", _module(name))
    repo.commit("before")
    for name in "abcde":
        repo.write(f"pkg/{name}.py", _module(name).replace("return y *", f"return PLANTED_{name.upper()} *"))
    repo.commit("after")
    return repo


def _diff(repo) -> str:
    return diff_text(repo.path, "HEAD~1", "HEAD")


def _changed(texts: list[str]) -> dict[str, tuple[dict[int, str], dict[int, str]]]:
    """Every changed line by file and number, over the parts: what is there twice or under a wrong number shows."""
    out: dict[str, tuple[dict[int, str], dict[int, str]]] = defaultdict(lambda: ({}, {}))
    for file in (f for t in texts for f in parse_unified(t).files):
        gone, new = out[file.new_path or file.old_path or ""]
        for hunk in file.hunks:
            assert not (gone.keys() & hunk.removed.keys() or new.keys() & hunk.added.keys())
            gone.update(hunk.removed)
            new.update(hunk.added)
    return dict(out)


def _report(repo):
    return engine.review(repo.path, "HEAD~1..HEAD", graphs=False)


def test_a_change_that_the_model_holds_is_one_question_as_git_writes_it(long_change):
    diff = _diff(long_change)
    got = split(long_change.path, "HEAD", diff, len(diff))
    assert (got.parts, got.others, got.unread) == ([diff], [""], {})


def test_a_longer_one_is_read_in_parts_and_every_changed_line_is_in_one_of_them(long_change):
    diff = _diff(long_change)
    got = split(long_change.path, "HEAD", diff, SIZE)
    assert len(got.parts) == 5 and all(len(p) <= SIZE for p in got.parts)
    assert _changed(got.parts) == _changed([diff])
    assert got.paths == [[f"pkg/{name}.py"] for name in "abcde"]


@pytest.mark.parametrize("count", [2, 3, 5, 7])
def test_parts_for_readers_side_by_side_are_of_one_length_and_a_test_goes_with_its_code(long_change, count):
    for name in ("tests/test_b.py", "tests/test_e.py", "uv.lock"):
        long_change.write(name, _module(name.partition(".")[0].rpartition("/")[2], 15))
    long_change.commit("tests, too")
    diff = diff_text(long_change.path, "HEAD~2", "HEAD")
    aside = {"tests/test_b.py": {"pkg/b.py": 3}, "tests/test_e.py": {"pkg/a.py": 1, "pkg/e.py": 2}}
    got = side_by_side(long_change.path, "HEAD", diff, count, aside, len(diff))
    code = [sum(len(one.text) for one in patches(part) if one.path.startswith("pkg/")) for part in got.parts]
    assert 2 <= len(got.parts) <= count and _changed(got.parts) == _changed([diff]) and max(code) <= 2 * min(code) + SIZE
    for test, its in (("tests/test_b.py", "pkg/b.py"), ("tests/test_e.py", "pkg/e.py")):
        assert [its in paths for paths in got.paths if test in paths] == [True]
    assert sum("uv.lock" in paths for paths in got.paths) == 1 and not got.unread
    assert side_by_side(long_change.path, "HEAD", diff, count, aside, 10).unread == {"uv.lock": "a lock file"}
    all_one = side_by_side(long_change.path, "HEAD", diff, count, {f"pkg/{name}.py": {"pkg/a.py": 9} for name in "bcde"}, len(diff))
    assert max(map(len, all_one.parts)) < len(diff) * 3 // 4  # not all of them go where they belong when that is one part
    assert all(f"This is part {n} of {len(got.parts)}" in other and "you can open them" in other for n, other in enumerate(got.others, 1))


@pytest.mark.parametrize("size", [400, 900, 2_000])
def test_one_file_longer_than_a_part_is_cut_before_a_definition_with_the_right_line_numbers(git_repo, size):
    repo = git_repo("one")
    repo.write("readme.md", "x\n")
    repo.commit("before")
    repo.write("big.py", "import os\n\n\n" + _module("big", 200))
    repo.commit("after")
    diff = _diff(repo)
    got = split(repo.path, "HEAD", diff, size)
    assert len(got.parts) > 1 and _changed(got.parts) == _changed([diff])
    first = [re.split(r"(?m)^@@.*\n", part)[1].splitlines()[0] for part in got.parts[1:]]
    assert all(line.startswith("+def big_") for line in first)


@pytest.mark.parametrize("size", [400, 401, 407, 413, 900])
def test_the_place_that_git_writes_beside_a_hunk_costs_no_line(git_repo, size):
    """git names the function round a hunk in up to 80 bytes; room was kept for less, and the last lines of a part were cut."""
    repo = git_repo("named")
    head = f"def {'a_function_with_a_name_that_is_as_long_as_git_shows_it_' * 2}(x):\n"
    row = "    x += {}  # {}\n"
    repo.write("a.py", head + "".join(row.format(n, "o" * (n % 7)) for n in range(200)))
    repo.commit("before")
    repo.write("a.py", head + "".join(row.format(n, "o" * (n % 7)) if n < 4 else row.format(-n, "n" * (n % 11)) for n in range(200)))
    repo.commit("after")
    diff = _diff(repo)
    got = split(repo.path, "HEAD", diff, size)
    assert len(got.parts) > 1 and all(len(p) <= size for p in got.parts) and not got.unread
    assert _changed(got.parts) == _changed([diff])


def test_a_hunk_of_kept_new_and_removed_lines_keeps_its_numbers_when_it_is_cut(git_repo):
    repo = git_repo("mixed")
    old = [f"row_{n} = {n}\n" for n in range(200)]
    new = [line for n, row in enumerate(old) for line in ([] if n % 5 == 1 else [row, f"added_{n} = 1\n", "\n"] if n % 5 == 3 else [row])]
    repo.write("a.py", "".join(old))
    repo.commit("before")
    repo.write("a.py", "".join(new))
    repo.commit("after")
    diff = _diff(repo)
    assert diff.count("\n@@ ") == 1
    got = split(repo.path, "HEAD", diff, 700)
    assert len(got.parts) > 3 and _changed(got.parts) == _changed([diff])


@pytest.mark.parametrize(
    ("setting", "value"),
    [
        ("diff.suppressBlankEmpty", "true"),  # an empty line for a blank one that did not change: the count went wrong
        ("diff.mnemonicPrefix", "true"),
        ("diff.noprefix", "true"),
        ("diff.context", "9"),
        ("diff.interHunkContext", "20"),
        ("diff.algorithm", "patience"),
        ("diff.made.textconv", "sort"),
        ("color.ui", "always"),
    ],
)
@pytest.mark.parametrize("committed", [True, False])
def test_no_setting_of_git_changes_what_the_model_reads(git_repo, setting, value, committed):
    repo = git_repo("settings")
    text = "".join(f"a_{n} = {n}\n\n" for n in range(120, 0, -1))
    repo.write(".gitattributes", "b/c.py diff=made\n")
    repo.write("b/c.py", text)
    repo.commit("before")
    repo.write("b/c.py", text.replace("0\n", "0  # new\n"))
    if committed:
        repo.commit("after")
    ends = ("HEAD~1", "HEAD") if committed else ("HEAD", engine.WORKTREE)
    plain = diff_text(repo.path, *ends)
    assert "+++ b/b/c.py" in plain and "\n \n" in plain
    repo.git("config", setting, value)
    assert diff_text(repo.path, *ends) == plain


def test_each_piece_of_a_long_file_is_told_which_lines_the_others_hold(git_repo, monkeypatch):
    repo = git_repo("pieces")
    repo.write("a.py", "x = 1\n")
    repo.write("b.py", "x = 1\n")
    repo.commit("before")
    repo.write("a.py", _module("a", 400))
    repo.write("b.py", "x = 2\n")
    repo.commit("after")
    got = split(repo.path, "HEAD", _diff(repo), SIZE)
    held = got.paths
    assert sum("a.py" in paths for paths in held) > 2
    for n, (paths, others) in enumerate(zip(held, got.others, strict=True)):
        if "a.py" not in paths:
            continue
        told = next(line for line in others.splitlines() if line.startswith("- a.py"))
        mine = {line for hunk in parse_unified(got.parts[n]).files[0].hunks for line in hunk.added}
        ranges = [range(int(a), int(b) + 1) for a, b in re.findall(r"(\d+)-(\d+)", told)]
        rest = {
            line
            for other, text in enumerate(got.parts)
            if other != n and "a.py" in held[other]
            for f in parse_unified(text).files
            if f.new_path == "a.py"
            for h in f.hunks
            for line in h.added
        }
        assert "goes on in" in told and ranges and rest <= {line for r in ranges for line in r}
        assert not mine & {line for r in ranges for line in r}


def test_a_piece_that_nobody_read_is_named_with_its_lines(git_repo, monkeypatch):
    repo = git_repo("piece")
    repo.write("a.py", "x = 1\n")
    repo.commit("before")
    repo.write("a.py", _module("a", 150))
    repo.commit("after")
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    report = _report(repo)

    def reads(prompt: str, _model: str) -> str:
        if "def a_0(" in prompt:
            raise RuntimeError("usage limit")
        return '{"issues": []}'

    issues_pass(repo.path, report, reads, facts=False)
    [problem] = report.problems
    first, last = re.match(r"not read: a\.py lines (\d+)-(\d+) \(", problem).groups()  # type: ignore[union-attr]
    assert int(first) == 1 and 5 < int(last) < 100


def test_a_file_that_takes_most_of_the_parts_is_named_before_anybody_is_asked(git_repo, monkeypatch):
    """Each part is a call with its price: who added a long file that no person wrote can stop here and mark it."""
    repo = git_repo("fixture")
    repo.write("a.py", "x = 1\n")
    repo.commit("before")
    repo.write("a.py", "x = 2\n")
    repo.write("rows.json", '{"a": 1}\n' * 600)
    repo.commit("after")
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    said: list[str] = []

    def reads(_prompt: str, _model: str) -> str:
        assert said
        return '{"issues": []}'

    issues_pass(repo.path, _report(repo), reads, facts=False, say=said.append)
    parts = int(re.search(r"in (\d+) parts", said[0])[1])  # type: ignore[index]
    assert parts > 5 and said[1:] == [  # a.py has a part of its own
        f"rows.json alone is in {parts - 1} of them; if no person wrote it, `rows.json linguist-generated` in .gitattributes leaves it out"
    ]


def test_the_pieces_of_a_long_deleted_file_are_told_its_old_lines(git_repo):
    repo = git_repo("gone")
    repo.write("a.py", _module("a", 400))
    repo.write("b.py", "x = 1\n")
    repo.commit("before")
    (repo.path / "a.py").unlink()
    repo.commit("after")
    got = split(repo.path, "HEAD", _diff(repo), SIZE)
    assert len(got.parts) > 2
    first = next(line for line in got.others[0].splitlines() if line.startswith("- a.py"))
    ranges = [(int(a), int(b)) for a, b in re.findall(r"(\d+)-(\d+)", first)]
    gone = [sorted(_changed([part])["a.py"][0]) for part in got.parts[1:]]
    assert ranges == [(rows[0], rows[-1]) for rows in gone] and "as it was before" in first


@pytest.mark.parametrize("odd", ["\x0c", "\u2028", "\x1c", "\r"])
def test_only_a_line_end_of_git_ends_a_line(git_repo, odd):
    """Python also ends a line at a form feed, which old C and Python files have."""
    repo = git_repo("feed")
    repo.write("a.py", "x = 1\n")
    repo.commit("before")
    (repo.path / "a.py").write_bytes("".join(f"a_{n} = 'b{odd}c'\n" for n in range(60)).encode())
    repo.commit("after")
    diff = _diff(repo)
    got = split(repo.path, "HEAD", diff, 500)
    rows = [row for part in got.parts for row in part.split("@@\n", 1)[1].split("\n")[:-1]]
    assert rows == diff.split("@@\n", 1)[1].split("\n")[:-1]
    heads = [re.search(r"@@ -\S+ \+(\d+),(\d+) @@", part).groups() for part in got.parts]  # type: ignore[union-attr]
    assert [int(a) for a, _ in heads] == [1 + sum(int(n) for _, n in heads[:k]) for k in range(len(heads))]


def test_a_file_that_comes_in_pieces_is_named_once_with_all_that_changes_in_it(long_change):
    diff = _diff(long_change)
    pieces = "".join(
        piece for file in patches(diff) for piece in cut_file(file.text, 400)
    )  # as a change that is too large for one review comes
    assert pieces.count("diff --git a/pkg/a.py") > 1
    got = side_by_side(long_change.path, "HEAD", pieces, 2, {}, len(diff))
    for other in got.others:
        rows = [row for row in other.split("\n") if row.startswith("- ")]
        assert (
            rows and len({row.split()[1] for row in rows}) == len(rows) and all("(+8 -8)" in row or " goes on in " in row for row in rows)
        )


def test_only_a_model_that_can_open_files_is_told_to(long_change, monkeypatch):
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    asked: list[str] = []
    for opens in (True, False):
        issues_pass(
            long_change.path, _report(long_change), lambda p, _m: asked.append(p) or '{"issues": []}', facts=False, opens_files=opens
        )
    assert ["you can open them" in p for p in asked] == [True] * 5 + [False] * 5


def test_of_a_line_longer_than_a_question_the_beginning_is_read_and_what_follows_it_too(git_repo):
    repo = git_repo("wide")
    repo.write("app.min.js", "a()\n")
    repo.commit("before")
    repo.write("app.min.js", "a()\n" + "b('" + "z" * 5_000 + "')\n" + "c()\n")
    repo.commit("after")
    got = split(repo.path, "HEAD", _diff(repo), 600)
    assert all(len(part) <= 600 for part in got.parts) and "+b('zzz" in "".join(got.parts) and "+c()" in "".join(got.parts)
    assert got.unread == {"app.min.js": "a line of it is longer than a question holds: only its beginning was read"}


LOCK = "".join(f'"p{n}": "{n}.0.0",\n' for n in range(20_000))


def test_an_edit_beside_a_lock_file_a_binary_and_a_generated_file_is_in_the_question(git_repo, monkeypatch):
    repo = git_repo("lock")
    repo.write(".gitattributes", "gen/* linguist-generated\n")
    repo.write("package-lock.json", LOCK)
    repo.write("gen/api.js", _module("gen", 4_000))
    repo.write("shop/cart.js", "export const total = 1\n")
    repo.commit("before")
    repo.write("package-lock.json", LOCK.replace(".0.0", ".0.1"))
    repo.write("gen/api.js", _module("gen", 4_000).replace("y *", "y +"))
    (repo.path / "logo.png").write_bytes(b"\0\1" * 900)
    repo.write("shop/cart.js", "export const total = 2\n")
    repo.commit("after")
    monkeypatch.setattr(llm, "room", lambda _model: 60_000)
    asked: list[str] = []
    report = _report(repo)
    issues_pass(repo.path, report, lambda prompt, _model: asked.append(prompt) or '{"issues": []}', facts=False)
    [question] = asked
    assert "+export const total = 2" in question and "logo.png" in question and '"p1"' not in question
    [note] = report.notes  # what nobody read is said, with the reason
    assert "gen/api.js (generated, as the project's .gitattributes says)" in note and "package-lock.json (a lock file)" in note
    assert note in render_answer(report, as_said(report, [], "a model"))


def test_what_the_project_says_of_a_file_goes_before_its_name(git_repo):
    repo = git_repo("marks")
    repo.write(".gitattributes", "yarn.lock -linguist-generated\nschema.py linguist-generated=true\n")
    repo.commit("before")
    paths = ["yarn.lock", "go.sum", "sub/Cargo.lock", "schema.py", "a b.py"]
    marked = whole.written_by_tools(repo.path, "HEAD", paths)
    assert marked == {
        "go.sum": "a lock file",
        "sub/Cargo.lock": "a lock file",
        "schema.py": "generated, as the project's .gitattributes says",
    }


def test_a_git_that_reads_no_attributes_of_a_commit_reads_those_of_the_folder(git_repo, monkeypatch):
    """`git check-attr --source` came with git 2.40."""
    repo = git_repo("old")
    repo.write(".gitattributes", "made.py linguist-generated\n")
    repo.write("made.py", "x = 1\n")
    repo.commit("before")
    real = whole.git

    def older(path: Path, *args: str, **kw: Any) -> Any:
        if any(a.startswith("--source") for a in args):
            raise RuntimeError("error: unknown option `source=HEAD'")
        return real(path, *args, **kw)

    monkeypatch.setattr(whole, "git", older)
    assert whole.written_by_tools(repo.path, "HEAD", ["made.py", "uv.lock", "own.py"]) == {
        "made.py": "generated, as the project's .gitattributes says",
        "uv.lock": "a lock file",
    }


def test_what_is_a_lock_file_comes_from_the_list_that_github_goes_by():
    listed = tomllib.loads(Path(whole.__file__).with_name("linguist.toml").read_text())
    assert listed["source"].endswith(f"/tree/v{listed['version']}/lib/linguist")
    assert {"package-lock.json", "yarn.lock", "go.sum", "cargo.lock", "uv.lock", "gemfile.lock"} <= whole.LOCK_FILES


@pytest.mark.parametrize("name", ["app.toml", "app.graphql", "app.proto", "deploy.yaml", "rows.csv", "a.sql", "uv.lock"])
@pytest.mark.parametrize("says", ["", " -linguist-generated"])
def test_the_format_of_a_long_file_does_not_decide_that_it_is_left_out(git_repo, name, says):
    """Of a long file in one of GitHub's data formats only the first fifty lines were read: a schema or a configuration that a
    person wrote lost the rest. `-linguist-generated` is how a project says that a person wrote a file, also one named like a lock."""
    if name == "uv.lock" and not says:
        return
    repo = git_repo("own")
    repo.write(".gitattributes", f"{name}{says}\n")
    repo.commit("before")
    repo.write(name, "".join(f"field_{n} = {n}\n" for n in range(300)) + "THE_LAST_FIELD\n")
    repo.commit("after")
    got = split(repo.path, "HEAD", _diff(repo), 800)
    assert not got.unread and "THE_LAST_FIELD" in got.parts[-1]
    assert _changed(got.parts) == _changed([_diff(repo)])


def test_a_change_of_nothing_but_a_lock_file_is_read_where_it_fits_and_nobody_is_asked_about_nothing(git_repo, monkeypatch):
    repo = git_repo("only")
    repo.write("yarn.lock", "a 1\n")
    repo.commit("before")
    repo.write("yarn.lock", "a 2\n" * 400)
    repo.commit("after")
    diff = _diff(repo)
    assert split(repo.path, "HEAD", diff, 60_000).parts == [diff]
    monkeypatch.setattr(llm, "room", lambda _model: 500)
    report = _report(repo)
    drafts = issues_pass(repo.path, report, lambda *_a: pytest.fail("asked about nothing"), facts=False)
    assert drafts.issues == [] and "yarn.lock (a lock file)" in report.notes[0]


def _claim(path: str, line: int, what: str, *evidence: str) -> dict[str, Any]:
    cites = [{"kind": "diff", "path": e.split(":")[0], "line": int(e.split(":")[1]), "text": ""} for e in evidence]
    return {"path": path, "line": line, "symbol": "", "what": what, "evidence": cites, "fix": "", "confidence": 9}


def test_a_fault_in_each_part_and_one_between_two_parts_are_all_named_once(long_change, monkeypatch):
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    asked: list[str] = []

    def reads(prompt: str, _model: str) -> str:
        """A model that finds what is planted in its part, and, seeing that b changes, how a uses it."""
        asked.append(prompt)
        change = prompt[prompt.index("## Diff") : prompt.index("## The other parts")]
        found = [_claim(f"pkg/{n.lower()}.py", 3, f"PLANTED_{n}") for n in re.findall(r"PLANTED_([A-E])", change)[:1]]
        others = prompt[prompt.index("## The other parts") :]
        if "pkg/a.py" in change or "pkg/b.py" in change:
            assert ("pkg/b.py" if "pkg/a.py" in change else "pkg/a.py") in others
            found.append(_claim("pkg/a.py", 8, "a passes b what b no longer takes", "pkg/b.py:3"))
        return json.dumps({"issues": found})

    said: list[str] = []
    report = _report(long_change)
    drafts = issues_pass(long_change.path, report, reads, facts=False, say=said.append)
    assert len(asked) == 5 == report.stats["model_prompt"]["parts"]
    named = sorted(c["what"] for c in drafts.issues)
    assert named == [*(f"PLANTED_{n}" for n in "ABCDE"), "a passes b what b no longer takes"]
    assert said == [f"this change is long: {llm.REVIEW_MODEL} reads it in 5 parts, each asked by itself"]
    assert "- pkg/e.py (+8 -8): def e_0(x):; def e_1(x):" in asked[0] or any("- pkg/e.py (+8 -8)" in a for a in asked)


def test_two_different_faults_on_one_line_are_both_told(long_change, monkeypatch):
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    shows = {"PLANTED_A": ("one", "pkg/b.py:3"), "PLANTED_B": ("another", "pkg/c.py:3"), "PLANTED_C": ("one, told again", "pkg/b.py:3")}

    def reads(prompt: str, _model: str) -> str:
        change = prompt[: prompt.index("## The other parts")]
        return json.dumps({"issues": [_claim("pkg/a.py", 8, *said) for name, said in shows.items() if name in change]})

    drafts = issues_pass(long_change.path, _report(long_change), reads, facts=False)
    assert [c["what"] for c in drafts.issues] == ["one", "another", "one, told again"]  # what is one, the words do not tell


def test_the_worst_of_every_part_stands_before_the_least_of_any(long_change, monkeypatch):
    """Each part lists its worst problem first. One part after the other put the worst of the second under the least of the first."""
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    said = {"A": ["the worst of a", "less", "the least of a"], "B": ["the worst of b"], "D": ["the worst of d", "the least of d"]}

    def reads(prompt: str, _model: str) -> str:
        change = prompt[: prompt.index("## The other parts")]
        return json.dumps(
            {
                "issues": [
                    _claim(f"pkg/{n.lower()}.py", 3 + 5 * k, w) for n in said if f"PLANTED_{n}" in change for k, w in enumerate(said[n])
                ]
            }
        )

    drafts = issues_pass(long_change.path, _report(long_change), reads, facts=False)
    assert [c["what"] for c in drafts.issues] == [
        "the worst of a",
        "the worst of b",
        "the worst of d",
        "less",
        "the least of d",
        "the least of a",
    ]


def test_two_faults_that_one_part_names_on_one_line_are_both_told(long_change, monkeypatch):
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    two = json.dumps({"issues": [_claim("pkg/a.py", 3, "one"), _claim("pkg/a.py", 3, "another")]})
    none = '{"issues": []}'
    drafts = issues_pass(
        long_change.path, _report(long_change), lambda p, _m: two if "PLANTED_A" in p.partition("## The other")[0] else none, facts=False
    )
    assert [c["what"] for c in drafts.issues] == ["one", "another"]


def test_two_rounds_over_a_long_change_keep_each_place_once(long_change, monkeypatch):
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    say = json.dumps({"issues": [_claim("pkg/a.py", 3, "the same")]})
    asked: list[str] = []
    how = ["--draws", "2", "--checker", "none", "--format", "json"]
    out = _review(long_change, monkeypatch, lambda p, _m: asked.append(p) or say, *how)
    assert len(json.loads(out.stdout)["issues"]) == 1 and sorted(asked) == sorted(2 * list(dict.fromkeys(asked))) and len(asked) == 10


def test_what_the_parts_say_of_one_place_is_told_the_worst_first_and_the_same_words_once(long_change, monkeypatch):
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    grades = iter(["low", "high", "medium", "low", "low"])

    def reads(_prompt: str, _model: str) -> str:
        grade = next(grades)
        return json.dumps({"issues": [_claim("pkg/a.py", 3, f"as {grade}") | {"severity": grade}]})

    out = json.loads(_review(long_change, monkeypatch, reads, "--format", "json").stdout)
    assert [(i["severity"], i["what"]) for i in out["issues"]] == [("high", "as high"), ("medium", "as medium"), ("low", "as low")]


@pytest.mark.parametrize("turn", [1, -1])
@pytest.mark.parametrize(
    ("gate", "closes", "beside"),
    [
        ("medium", {"severity": "medium"}, {"severity": "high", "new": False}),
        ("medium", {}, {"new": False}),
        ("high", {}, {"severity": "medium"}),
    ],
    ids=["new beside older", "neither is graded", "not graded beside medium"],
)
def test_what_closes_a_gate_is_not_set_aside_for_what_another_part_says_there(long_change, monkeypatch, gate, closes, beside, turn):
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    said = iter([closes, beside][::turn])
    asked = threading.Lock()

    def reads(_prompt: str, _model: str) -> str:
        with asked:
            says = next(said, None)
        return json.dumps({"issues": [_claim("pkg/a.py", 3, "closes" if says is closes else "beside") | says] if says is not None else []})

    out = _review(long_change, monkeypatch, reads, "--fail-on", gate, "--format", "json")
    assert out.exit_code == 1 and "closes" in [i["what"] for i in json.loads(out.stdout)["issues"]]


def test_a_part_that_nobody_answered_for_makes_the_review_incomplete_and_is_named(long_change, monkeypatch, capsys):
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)

    def reads(prompt: str, _model: str) -> str:
        if "PLANTED_C" in prompt:
            raise RuntimeError("too many requests")
        return json.dumps({"issues": [_claim("pkg/a.py", 3, "found")]})

    report = _report(long_change)
    drafts = issues_pass(long_change.path, report, reads, facts=False)
    assert len(drafts.issues) == 1 and report.verdict() == "incomplete"
    [problem] = report.problems
    assert (
        problem.startswith("not read: pkg/c.py (") and "too many requests" not in problem and "too many requests" in capsys.readouterr().err
    )
    with pytest.raises(RuntimeError, match="no network"):
        issues_pass(long_change.path, _report(long_change), lambda *_a: (_ for _ in ()).throw(RuntimeError("no network")), facts=False)


def test_of_a_part_that_is_read_twice_a_lost_answer_is_said(long_change, monkeypatch):
    """Every part was read, so nothing was said: that half of a second look is missing."""
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)
    lost: list[str] = []

    def reads(prompt: str, _model: str) -> str:
        if "PLANTED_C" in prompt and not lost:
            lost.append(prompt)
            raise RuntimeError("too many requests")
        return json.dumps({"issues": [_claim("pkg/a.py", 3, "found")]})

    out = _review(long_change, monkeypatch, reads, "--quick", "--format", "json")
    data = json.loads(out.stdout)
    assert out.exit_code == 0 and data["verdict"] != "incomplete"
    assert any(n.startswith("1 of 10 answers did not come, so some problems may be missing here") for n in data["notes"])
    assert (
        "too many requests" in out.stderr and "too many requests" not in out.stdout
    )  # a report is posted, and these are the service's words


def _review(repo, monkeypatch, reads, *options: str):
    """The command as a user types it, with *reads* in place of Codex."""
    monkeypatch.setattr(backend.shutil, "which", lambda name: f"/bin/{name}" if name == "codex" else None)
    monkeypatch.setenv("CODEX_API_KEY", "made-up")  # a login, on every machine
    monkeypatch.setattr(backend, "pick_codex", lambda *_a, **_k: ("codex", reads))
    monkeypatch.setattr(backend, "export_tree", lambda _repo, _sha, folder: folder)
    return CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(repo.path), "--backend", "codex", *options])


@pytest.mark.parametrize("found", [[], [("pkg/a.py", 3, "a fault in a part that was read")]])
@pytest.mark.parametrize("options", [[], ["--fail-on", "minor"], ["--format", "json"], ["--format", "markdown"]])
@pytest.mark.parametrize("said", [None, '{"issues": [{"path": "pkg/c.py", "what": "cut o', "Nothing to say.", '{"issues": "no reply"}'])
def test_a_review_that_did_not_read_all_never_passes(long_change, monkeypatch, options, found, said):
    """One part ran into the user's limit (None) or got an answer that cannot be read, the others found nothing: the command said
    "No issues found" and ended with 0."""
    monkeypatch.setattr(llm, "room", lambda _model: SIZE)

    def reads(prompt: str, _model: str) -> str:
        if "PLANTED_C" in prompt.partition("## The other parts")[0]:
            if said is None:
                raise RuntimeError("usage limit")
            return said
        return json.dumps({"issues": [_claim(*f) for f in found if "PLANTED_A" in prompt]})

    done = _review(long_change, monkeypatch, reads, *options)
    assert done.exit_code == 2, done.output
    assert "Error: incomplete review: not read: pkg/c.py" in done.stderr
    assert ("cannot be read" if said else "usage limit") in done.stderr
    if "json" in options:
        told = json.loads(done.stdout)
        assert told["verdict"] == "incomplete" and "incomplete" in told["headline"] and len(told["issues"]) == len(found)
    else:
        assert "No issues found\n" not in done.stdout and "No issues found**" not in done.stdout
        assert "incomplete" in done.stdout and all(what in done.stdout for _, _, what in found)


def test_a_range_without_a_change_is_not_called_clean(long_change):
    done = CliRunner().invoke(cli, ["review", "HEAD..HEAD", "--repo", str(long_change.path), "--no-model", "--format", "json"])
    assert done.exit_code == 2 and json.loads(done.stdout)["headline"].startswith("Nothing was reviewed")


def test_a_change_that_nobody_read_is_not_called_clean(git_repo, monkeypatch):
    repo = git_repo("locked")
    repo.write("yarn.lock", "a 1\n")
    repo.commit("before")
    repo.write("yarn.lock", "a 2\n" * 400)
    repo.commit("after")
    monkeypatch.setattr(llm, "room", lambda _model: 500)
    done = _review(repo, monkeypatch, lambda *_a: pytest.fail("asked about nothing"), "--format", "json")
    said = json.loads(done.stdout)
    assert (done.exit_code, said["verdict"]) == (0, "not-reviewed")
    assert said["headline"].startswith("Nothing was reviewed") and "yarn.lock (a lock file)" in " ".join(said["notes"])
    report = engine.review(repo.path, "HEAD~1..HEAD")  # the older pass (--llm) said "no question was asked"
    assert llm.llm_pass(repo.path, report, complete=lambda *_a: pytest.fail("asked about nothing")) == []
    assert "yarn.lock (a lock file)" in " ".join(report.notes)


def test_who_checks_a_claim_gets_the_files_it_speaks_of_whatever_their_place(long_change, monkeypatch):
    monkeypatch.setattr(crosscheck, "room", lambda _model: SIZE)
    asked: list[str] = []
    issue = Issue("minor", "pkg/e.py", 3, "a claim", [Cite("diff", "", "pkg/d.py", 3)])
    report = engine.review(long_change.path, "HEAD~1..HEAD", cache_dir=None)
    crosscheck.crosscheck(long_change.path, report, [issue], lambda p, _m: asked.append(p) or "{}", "m", _diff(long_change))
    assert "PLANTED_E" in asked[0] and "# not shown here, or not all of it: pkg/a.py" in asked[0]


def test_the_whole_diff_goes_to_the_checker_where_it_fits(long_change):
    diff = _diff(long_change)
    assert about(diff, {"pkg/e.py"}, len(diff)) == diff
    assert [p.path for p in patches(diff)] == [f"pkg/{n}.py" for n in "abcde"]


def test_a_part_comes_from_what_the_model_holds_and_a_model_we_do_not_know_gets_the_smallest():
    prices = load_prices()
    assert all(price["context"] >= 100_000 for price in prices.values())
    rooms = {name: whole.room(name) for name in prices}
    assert rooms["gpt-6.2-sol"] > rooms["gpt-6.3-astra"] >= 200_000 and whole.room("a-new-model") == min(rooms.values())
