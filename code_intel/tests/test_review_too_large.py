"""Of a change that is too large for one review as much is read as it can judge, what most other code hangs on first, and the rest is named."""

from __future__ import annotations

import json

import pytest

from code_intel.review import flows, too_large
from code_intel.review.code_view import in_the_change
from code_intel.review.too_large import MOST_LINES, MOST_TOKENS, is_too_large, not_in, read_of
from code_intel.review.ways.links import Around
from code_intel.review.whole import patches


def _rows(text: str) -> list[str]:
    """The changed lines of a diff."""
    return [row for row in text.split("\n") if row[:1] in ("+", "-") and row[:4] not in ("+++ ", "--- ")]


@pytest.fixture
def read(git_repo):
    """What is read of a change of *old* to *new*, and its whole text."""

    def of(old: dict[str, str], new: dict[str, str], *, most: int = MOST_LINES, tools: dict[str, str] | None = None, graph: bool = True):
        repo = git_repo("shop")
        for files in (old, new):
            for path, text in files.items():
                repo.write(path, text)
            repo.commit("state")
        with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, change):
            assert report.context is not None
            tools = tools or {}
            return read_of(change, tools, most, report.context, Around(report.context)) if graph else read_of(change, tools, most), change

    return of


def _functions(many: int, body: int = 1) -> list[str]:
    more = "    y += 1\n" * (body - 1)
    return [f"def f{n}(x):\n    y = x + {n}\n{more}    return y\n\n\n" for n in range(many)]


@pytest.mark.parametrize("graph", [True, False], ids=["with the graph", "without"])
@pytest.mark.parametrize(("functions", "is_read"), [(300, True), (600, True), (601, False), (900, False)])
def test_a_review_reads_three_thousand_changed_lines_and_names_what_it_does_not_read(read, functions, is_read, graph):
    files = {f"m{k}.py": "".join(_functions(functions)[k::4]) for k in range(4)}
    used = {"use.py": "from m2 import f2\n\n\ndef use():\n    return f2(1)\n"}
    found, change = read({"readme.md": "x\n"} | used, files, graph=graph)
    rows = len(_rows(found.text))
    assert found.lines == len(_rows(change)) and rows <= MOST_LINES and is_too_large(change, {}, MOST_LINES) != is_read
    if is_read:
        assert found.text == change and found.unread == {} and found.said() == []
    else:
        assert rows > MOST_LINES * 3 // 4 and set(_rows(found.text)) < set(_rows(change))
        [said] = found.said()
        assert said.startswith(f"{found.lines:,} changed lines, more than one review can judge well: split it. Not read by the model: m")
        assert not graph or "def f2(x):" in found.text  # what other code uses goes first


def test_a_large_file_is_cut_before_a_definition_and_keeps_its_numbers(read):
    found, change = read({"a.py": "x = 1\n"}, {"long.py": "".join(_functions(300, 10))}, most=1_000)
    whole = in_the_change(change)["long.py"]
    assert in_the_change(found.text)["long.py"] < whole and 700 < len(_rows(found.text)) <= 1_000
    assert all(patch.text.partition("@@\n")[2].startswith("+def f") for patch in patches(found.text)), found.text[:400]
    assert list(found.unread) == ["long.py"] and found.unread["long.py"].endswith(" changed lines of it")


def test_what_nobody_wrote_does_not_count_and_an_ordinary_change_is_read_as_it_is(read):
    code = "def a(x):\n    if x:\n        return [1, 2]\n    return 1\n"
    old = {"a.py": code, "b.py": "def b():\n    return 1\n", "lock.json": "{}\n"}
    new = {
        "a.py": code.replace("[1, 2]", "[\n            1, 2]"),  # another layout
        "b.py": "def b():\n    return 2\n",
        "lock.json": "{\n" + "".join(f'"p{n}": "{n}",\n' for n in range(10_000)) + '"q": 1}\n',
    }
    lock = {"lock.json": "a lock file"}
    found, change = read(old, new, tools=lock)
    assert found.text == change and found.lines == 2 and found.unread == {} and not is_too_large(change, lock, MOST_LINES)
    found, _ = read(old, new | {"c.py": "".join(_functions(600))}, tools=lock)  # beside a large one it is not read, and named
    assert found.lines == 3_002 and found.unread["lock.json"] == "a lock file" and "same" in found.unread["a.py"]
    assert "lock.json (a lock file)" in found.said()[0]


def test_packed_code_is_no_way_around_the_bound(read):
    """A line can hold what thousands of others do: the text is counted, too."""
    files = {f"p{n}.py": "x = [" + "1, " * 60_000 + "]\n" for n in range(5)} | {"a.py": "def a():\n    return 1\n"}
    found, _ = read({"b.py": "y = 1\n"}, files)
    assert found.lines == 7 and len(found.unread) == 3 and len(found.text) <= 4 * MOST_TOKENS and "def a():" in found.text


@pytest.mark.parametrize("path", ["schema.sql", "conf.lua", "readme.md"])
def test_a_line_that_looks_like_the_head_of_a_file_counts(read, path):
    """``-- a comment`` that goes stands as ``--- a comment`` in the diff, and ``++ x`` that comes as ``+++ x``."""
    old, new = "".join(f"-- comment {n}\n" for n in range(2_000)), "".join(f"++ x{n}\n" for n in range(2_000))
    found, change = read({path: old}, {path: new})
    assert found.lines == 4_000 and is_too_large(change, {}, MOST_LINES) and list(found.unread) == [path]


def test_a_change_of_some_2500_lines_is_read_whole(read):
    """Nine changed files of such a one were read by nobody, one of them with a fault, and a reader said of another that it is missing."""
    found, change = read({"a.py": "x = 1\n"}, {f"m{n:03}.py": "".join(_functions(4)) for n in range(130)})
    assert found.lines == 2_600 and found.unread == {} and found.text == change


def test_a_long_table_keeps_no_code_out_and_a_short_file_goes_before_it(read):
    table = {"data/cities.csv": "".join(f"{n},city {n}\n" for n in range(MOST_LINES - 5))}
    code = {f"src/{name}.py": "".join(_functions(10)).replace("def f", f"def {name}") for name in ("ship", "zone")}
    found, _ = read({"a.py": "x = 1\n"}, table | code | {"tests/test_ship.py": "".join(_functions(5)), "shop.toml": "zones = 3\n"})
    assert list(found.unread) == ["data/cities.csv"] and {patch.path for patch in patches(found.text)} >= {
        *code,
        "tests/test_ship.py",
        "shop.toml",
    }


def test_code_that_has_no_parser_here_goes_before_a_long_table_and_new_code_before_deleted(read):
    table = {"data/cities.csv": "".join(f"{n},city {n}\n" for n in range(MOST_LINES - 10))}
    ruby = {f"lib/{name}.rb": "".join(f"{name}_{n} = {n}\n" for n in range(700)) for name in ("ship", "zone", "rate")}
    found, _ = read({"a.py": "x = 1\n"}, table | ruby)
    assert list(found.unread) == ["data/cities.csv"]
    code = {f"legacy/m{k}.py": "".join(_functions(200)) for k in range(4)}
    noted = {path: "".join("# gone\n" * 6 + one for one in _functions(200)) for path in code}
    # the files go; or they stay, with their code around what goes
    for name, before, after in (("ship", code, dict.fromkeys(code, "")), ("zone", noted, code)):
        found, _ = read(before, after | {f"src/{name}.py": "".join(_functions(140))}, graph=False)
        assert found.lines > MOST_LINES and found.unread and f"src/{name}.py" not in found.unread and f"+++ b/src/{name}.py" in found.text


def test_a_file_of_which_a_part_is_read_is_told_apart_from_one_that_nobody_reads(read):
    files = {"long.py": "".join(_functions(300, 10)), "uv.lock": "row\n" * 20}
    found, _ = read({"a.py": "x = 1\n"}, files, most=1_000, tools={"uv.lock": "a lock file"})
    gone, in_part = not_in(found.text, found.unread)
    assert gone == "uv.lock (a lock file)" and in_part.startswith("long.py (") and in_part.endswith(" changed lines of it)")
    many = {f"m{n}.py": "3 changed lines" for n in range(5_000)}
    assert not_in("", many)[0].endswith("m199.py (3 changed lines) and 4800 more") and not_in("", {}) == ("", "")


def test_every_file_that_was_not_read_is_named(read):
    found, _ = read({"a.py": "x = 1\n"}, {f"m{n:03}.py": "".join(_functions(4)) for n in range(300)})
    assert len(found.unread) > 60 and found.said()[0].endswith(f" and {len(found.unread) - 60} more, which the JSON names")


def test_one_line_that_no_question_holds_is_read_from_its_beginning(git_repo, monkeypatch, capsys):
    repo = git_repo("shop")
    repo.write("a.py", "x = 1\n")
    repo.commit("before")
    repo.write("packed.js", "x=[" + "1," * 250_000 + "]\n")
    repo.commit("after")
    monkeypatch.setattr(flows, "_without_a_shell", lambda *_a, **_k: '{"issues": []}')
    flows.main(["--repo", str(repo.path), "--base", "HEAD~1", "--head", "HEAD", "--model", "gpt-6.2-sol", "--stays"])
    said = json.loads(capsys.readouterr().out)
    assert "packed.js" in said["unread"] and any("packed.js" in why for why in said["open"])


@pytest.mark.parametrize("graph", [True, False], ids=["with the graph", "without"])
def test_both_readers_get_what_is_read_and_the_review_says_first_that_it_is_not_all(git_repo, monkeypatch, capsys, graph):
    repo, asked = git_repo("shop"), list[str]()
    repo.write(".code-intel.toml", "[review]\nmost_lines = 100\n")
    repo.commit("a project that wants less")
    for k in range(3):
        repo.write(f"m{k}.py", "".join(_functions(12)).replace("def f", f"def m{k}_"))
    repo.write("uv.lock", "".join(f"row {n}\n" for n in range(50)))
    repo.commit("three modules")

    def reader(prompt, _model, **_how):
        asked.append(prompt)
        return '{"issues": []}'

    monkeypatch.setattr(flows, "_without_a_shell", reader)
    if not graph:
        monkeypatch.setattr(flows.SnapshotBuilder, "at", lambda *_a, **_k: [][0])
    flows.main(["--repo", str(repo.path), "--base", "HEAD~1", "--head", "HEAD", "--model", "m", "--stays"])
    said = json.loads(capsys.readouterr().out)
    [first] = said["first"]
    assert first.startswith("180 changed lines, more than one review can judge well: split it.") and said["open"][0] == first
    assert said["unread"].pop("uv.lock") and (not graph or ", without what no person wrote: uv.lock\n" in asked[1])
    told = [not_in(asked[0], {path: much}) for path, much in said["unread"].items()]
    gone, in_part = (", ".join(filter(None, names)) for names in zip(*told, strict=True))
    assert gone and in_part and f"nobody reads them in this step: {gone}. They are there" in asked[0].replace(", uv.lock (a lock file)", "")
    assert f"nobody reads the rest of what changed in them: {in_part}. Judge the part that you have" in asked[0]
    assert not graph or f"stand in no question, context(file) shows what is in them: {gone}\n" in asked[1]
    assert not graph or f"a part stands in a question, context(file) shows the rest: {in_part}\n" in asked[1]
    assert len(asked) == (2 if graph else 1) and all("def m0_1(x):" in one or "def m1_1(x):" in one for one in asked)
    assert 60 < len(_rows(asked[0].partition("## The diff\n")[2].partition("\n## m")[0])) <= 100


def test_a_number_that_is_none_is_not_taken(git_repo):
    repo = git_repo("shop")
    for said, most in (
        ("most_lines = 5", 5),
        ("most_lines = 0", MOST_LINES),
        ('most_lines = "many"', MOST_LINES),
        ("most_lines =", MOST_LINES),
    ):
        repo.write(".code-intel.toml", f"[review]\n{said}\n")
        assert too_large.most_lines(repo.path) == most
