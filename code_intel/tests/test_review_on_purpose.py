"""What the author did on purpose is not raised, where the pull request says so itself: a comment, a docstring or a docs line that it adds, or its description. The
model is a stand-in that names words for each point; the program looks for them in what the author wrote."""

from __future__ import annotations

import json

import pytest

from code_intel.review import flows, on_purpose
from code_intel.review import graph_tools as gt
from code_intel.tests import test_review_one_reader as one_agent
from code_intel.tests.test_review_flows import ALONE, EMPTY, ISSUE, _model, _run

OLD = {
    "shop/cart.py": "# Carts of guests are kept for one day only.\ndef keep(cart):\n    return cart\n\n\ndef total(items):\n    # An empty cart costs nothing at all.\n    if not items:\n        return None  # nobody pays for nothing\n    return sum(items)\n\n\n# Prices are rounded to whole cents before they are\n# added, as the bank has always wanted it.\ndef price(n):\n    return n\n",
    "shop/pay.py": "def pay(due):\n    return due\n",
    "docs/cart.md": "# Carts\n\nA cart holds items.\n",
    "shop/guest.py": "# Guests have to sign in before they pay.\nGUESTS = 0\n",
    "docs/refunds.md": "# Refunds\n\nIn short,\nrefunds wait\nuntil the\nreceipt is\nthere.\n",
    "docs/words.md": "An order can be empty or refused.\nIt was so before.\n",  # words of a new comment, and not its sentence
    "tests/test_cart.py": "from shop.cart import total\n\n\ndef test_total():\n    assert total([1]) == 1\n",
    "src/cart.ts": "export function total(items: number[]) {\n  return items.length ? items[0] : null;\n}\n",
    "shop/cart.go": "package shop\n\nfunc Total(items []int) int {\n\treturn len(items)\n}\n",
    "src/cart.rs": "pub fn total(items: &[i32]) -> i32 {\n    items.len() as i32\n}\n",
}
NEW = {
    "shop/cart.py": '"""Carts.\n\nAn empty cart is an error from now on.\n"""\n\n\ndef total(items):\n    # An empty cart is refused, also where it gave None before.\n    if not items:\n        raise ValueError("empty")  # nobody pays for nothing\n    if len(items) > 99:\n        raise ValueError("# too many are refused")  # more than 99 are refused, too\n    # An empty cart costs nothing at all.\n    return sum(items)\n\n\ndef price(n):\n    if n:\n        # Prices are rounded to whole\n        # cents before they are added, as the bank has always wanted it.\n        # Carts of guests are kept for two days only.\n        return n\n    return 0\n\n\ndef late(n):\n    ("Late carts are refused, too.")\n    count = n\n    "Nobody waits for a late cart any more."\n    # In short, refunds wait until the\n    # receipt is there. Nobody asks for one later.\n    return count\n',
    "shop/pay.py": "# Carts of guests are kept for one day only.\ndef pay(due):\n    # Guests have to sign in before they pay.\n    return due\n",
    "docs/cart.md": "# Carts\n\nA cart holds items. An empty one is refused. Up to 12 | 24 carts are kept.\n",
    "tests/test_cart.py": 'import pytest\n\nfrom shop.cart import total\n\n\ndef test_total():\n    """An empty cart is refused with an error."""\n    with pytest.raises(ValueError):  # the empty cart is refused here\n        total([])\n',
    "tests/README.md": "The empty cart is refused, and this folder shows it.\n",
    "src/cart.ts": "/**\n * An empty list is refused with an error.\n */\nexport function total(items: number[]) {\n  'use the list as it is';\n  if (!items.length) throw new Error('empty'); // the caller has to look first\n  return items[0];\n}\n",
    "shop/cart.go": "package shop\n\n// Total refuses an empty list, for nobody can say what\n// it is worth.\nfunc Total(items []int) int {\n\treturn items[0]\n}\n",
    "src/late.ts": "// 空的购物车会返回错误所以没有人付款\nexport const late = 1;\n",
    "src/cart.rs": "/// An empty list ends the program.\npub fn total(items: &[i32]) -> i32 {\n    items[0]\n}\n\n#[cfg(test)]\nmod tests {\n    // The empty list ends the program here as well.\n    #[test]\n    #[should_panic]\n    fn it_ends() {\n        super::total(&[]); // it ends for an empty list\n    }\n    // No test here has a full list.\n}\n",
}
SAYS = "Refuse empty carts\n\nWhoever pays for an empty cart gets a `ValueError`\nfrom now on. ok\n\n<!-- Say why the empty cart is refused. -->\n"
#: Words of the author, and whether the change says them itself, so that they can take a point out.
SAID = {
    "an added comment": ("An empty cart is refused, also where it gave None before.", True),
    "an added docstring": ("An empty cart is an error from now on.", True),
    "a docstring in brackets": ("Late carts are refused, too.", True),
    "an added comment behind code": ("more than 99 are refused, too", True),
    "one word of an old comment is another": ("Carts of guests are kept for two days only.", True),
    "an added line of the docs": ("An empty one is refused.", True),
    "the half of it that an old comment has, too": ("Carts of guests are kept for", True),
    "a comment of TypeScript": ("An empty list is refused with an error.", True),
    "a comment of Go over two lines": ("Total refuses an empty list, for nobody can say what it is worth.", True),
    "a comment of Rust": ("An empty list ends the program.", True),
    "a docstring with its quotes": ('An empty cart is an error from now on.\n"""', True),
    "a comment of TypeScript with its stars": ("/**\n * An empty list is refused with an error.\n */", True),
    "a comment of Go with its marks": ("// Total refuses an empty list, for nobody can say what\n// it is worth.", True),
    "a comment of Go with the numbers of the question": (
        "+3 | // Total refuses an empty list, for nobody can say what\n+4 | // it is worth.",
        True,
    ),
    "the same on one line": ("// Total refuses an empty list, for nobody can say what 4 | // it is worth.", True),
    "words of the author that look like such a number": ("Up to 12 | 24 carts are kept.", True),
    "half of a sentence that has no blanks": ("购物车会返回错误", True),
    "an old comment with the number of the question": ("b7 | # An empty cart costs nothing at all.", False),
    "an old comment with its mark": ("# An empty cart costs nothing at all.", False),
    "marks alone": ("// // // // //", False),
    "the description": ("Whoever pays for an empty cart gets a `ValueError` from now on.", True),
    "a comment in a test": ("the empty cart is refused here", False),
    "the docstring of a test": ("An empty cart is refused with an error.", False),
    "the docs of the tests": ("The empty cart is refused, and this folder shows it.", False),
    "a comment between the tests of Rust": ("The empty list ends the program here as well.", False),
    "a comment below the tests of Rust": ("No test here has a full list.", False),
    "a comment in a test of Rust": ("it ends for an empty list", False),
    "an old comment further down": ("An empty cart costs nothing at all.", False),
    "an old comment behind new code": ("nobody pays for nothing", False),
    "the half of an old comment": ("An empty cart costs nothing", False),
    "an old comment in another file": ("Carts of guests are kept for one day only.", False),
    "a comment of a file that the change leaves alone": ("Guests have to sign in before they pay.", False),
    "an old comment with other breaks": (
        "Prices are rounded to whole cents before they are added, as the bank has always wanted it.",
        False,
    ),
    "an old sentence of a file that the change leaves alone, with other breaks": (
        "In short, refunds wait until the receipt is there.",
        False,
    ),
    "the new sentence behind it": ("Nobody asks for one later.", True),
    "both of them": ("In short, refunds wait until the receipt is there. Nobody asks for one later.", False),
    "a text behind an assignment": ("Nobody waits for a late cart any more.", False),
    "a text of TypeScript that stands there by itself": ("use the list as it is", False),
    "code": ("if not items:", False),
    "a text of the code": ("# too many are refused", False),
    "what nobody wrote": ("An empty cart gets an error.", False),
    "too few words": ("ok", False),
    "what the page of the pull request does not show": ("Say why the empty cart is refused.", False),
    "none": ("", False),
}


@pytest.fixture
def carts(git_repo):
    repo = git_repo("carts")
    for files, what in ((OLD, "carts"), (NEW, "refuse empty carts")):
        for path, text in files.items():
            repo.write(path, text)
        repo.commit(what)
    return repo


def _points(names):
    return [ALONE | {"path": "shop/cart.py", "line": 10, "symbol": "total", "what": f"{name}: it raises."} for name in names]


def _of(names, answers):
    """The answer of the model: *answers* has harm and words for the names of some points."""
    return json.dumps(
        {"answers": [{"n": n, "harm": h, "words": w} for n, name in enumerate(names, 1) for h, w in [answers.get(name, ("none", ""))]]}
    )


@pytest.fixture
def says(tmp_path):
    (tmp_path / "says.md").write_text(SAYS)
    return "--says", str(tmp_path / "says.md")


def test_a_point_that_is_meant_goes_only_by_what_the_change_itself_says(carts, monkeypatch, capsys, says):
    names = [*SAID, "a fault beside it"]
    ask, seen = _model(EMPTY, alone=json.dumps({"issues": _points(names)}))
    of_all = [
        issue["what"].partition(":")[0] for issue in _run(carts, monkeypatch, capsys, ask, *says)["issues"]
    ]  # in the order of the question
    answers = {name: ("none", words) for name, (words, _) in SAID.items()}
    ask, seen = _model(EMPTY, alone=json.dumps({"issues": _points(names)}), meant=_of(of_all, answers))
    said = _run(carts, monkeypatch, capsys, ask, *says)
    left = {issue["what"].partition(":")[0] for issue in said["issues"]}
    assert {name: name not in left for name in SAID} == {name: goes for name, (_, goes) in SAID.items()}
    assert "a fault beside it" in left
    assert {row["what"].partition(":")[0]: row["at"] for row in said["dropped"] if row["by"] == "the author"} == {
        "an added comment": "shop/cart.py:8",
        "an added docstring": "shop/cart.py:3",
        "an added comment behind code": "shop/cart.py:12",
        "one word of an old comment is another": "shop/cart.py:21",
        "the half of it that an old comment has, too": "shop/cart.py:21",
        "a docstring in brackets": "shop/cart.py:27",
        "the new sentence behind it": "shop/cart.py:31",
        "an added line of the docs": "docs/cart.md:3",
        "a comment of TypeScript": "src/cart.ts:2",
        "a comment of Go over two lines": "shop/cart.go:3",
        "a comment of Rust": "src/cart.rs:1",
        "a docstring with its quotes": "shop/cart.py:3",
        "a comment of TypeScript with its stars": "src/cart.ts:2",
        "a comment of Go with its marks": "shop/cart.go:3",
        "a comment of Go with the numbers of the question": "shop/cart.go:3",
        "the same on one line": "shop/cart.go:3",
        "words of the author that look like such a number": "docs/cart.md:3",
        "half of a sentence that has no blanks": "src/late.ts:1",
        "the description": "description",
    }
    assert not [note for note in said["notes"] if "it raises" in note or "means" in note]  # nobody is told of it
    assert len(said["uses"]) == 3 and "Say why" not in seen["meant"] and "one day only" not in seen["meant"]
    for prompt in (seen["prompt"], seen["meant"]):
        assert ("Refuse empty carts" in prompt) == (prompt == seen["meant"])  # who looks for faults does not see what is meant


@pytest.mark.parametrize(
    "row",
    [
        {"harm": "in"},
        {"harm": "leak"},
        {"harm": "loss"},
        {"harm": "None of these"},
        {"harm": None},
        {"words": ["An empty cart is refused"]},
        {"n": "1"},
        {"n": True},
    ],
    ids=str,
)
def test_no_word_of_the_author_takes_out_a_hole_and_no_doubtful_answer_does(carts, monkeypatch, capsys, says, row):
    sure = {"n": 1, "harm": "none", "words": "An empty cart is an error from now on."}
    other = sure | {"words": "An empty cart is refused, also where it gave None before."}
    for answers, left in (([sure, sure], 0), ([sure | row], 1), ([sure, sure | {"words": ""}], 1), ([sure, other], 1)):
        ask = _model(EMPTY, alone=json.dumps({"issues": _points(["one"])}), meant=json.dumps({"answers": answers}))[0]
        assert len(_run(carts, monkeypatch, capsys, ask, *says)["issues"]) == left


def test_a_point_of_the_worst_grade_or_without_one_stays_whatever_is_said_of_it(carts, monkeypatch, capsys, says):
    grades = {"high": True, "medium": False, "low": False, "": True}
    points = [point | {"severity": grade} for point, grade in zip(_points(["one"] * 4), grades, strict=True)]
    points = [point | {"what": f"{point['severity'] or 'none'}: it raises."} for point in points]
    all_ = json.dumps({"answers": [{"n": n, "harm": "none", "words": "An empty cart is an error from now on."} for n in range(1, 5)]})
    said = _run(carts, monkeypatch, capsys, _model(EMPTY, alone=json.dumps({"issues": points}), meant=all_)[0], *says)
    assert {issue["what"] for issue in said["issues"]} == {f"{grade or 'none'}: it raises." for grade, stays in grades.items() if stays}


def test_what_the_second_reader_found_can_be_meant_as_well_and_what_was_wrong_before_is_not_asked(carts, monkeypatch, capsys):
    own = ISSUE | {"path": "shop/pay.py", "line": 4, "symbol": "pay", "what": "It ends with an error.", "severity": "medium"}
    old = _points(["old"])[0] | {"line": 7, "new": False}  # a line that the change leaves as it was
    meant = _of(["own"], {"own": ("none", "An empty cart is an error from now on.")})
    ask, seen = _model(json.dumps({"issues": [own]}), alone=json.dumps({"issues": [old]}), meant=meant)
    said = _run(carts, monkeypatch, capsys, ask)
    assert [issue["what"] for issue in said["issues"]] == ["old: it raises."]
    assert "It ends with an error." in seen["meant"] and "it raises" not in seen["meant"] and "## The description" not in seen["meant"]


def test_where_nobody_can_say_it_every_point_stays_and_that_is_told(carts, monkeypatch, capsys, says):
    for meant in ("No.", '{"answers": {}}'):
        ask = _model(EMPTY, alone=json.dumps({"issues": _points(["one"])}), meant=meant)[0]
        said = _run(carts, monkeypatch, capsys, ask, *says)
        assert len(said["issues"]) == 1 and any("whether the author means" in note for note in said["notes"])

    def fails(*_args: object) -> list[tuple[str, int, str]]:
        raise RuntimeError("git grep failed")

    monkeypatch.setattr(on_purpose, "lines_matching", fails)
    said = _run(carts, monkeypatch, capsys, _model(EMPTY, alone=json.dumps({"issues": _points(["one"])}))[0], *says)
    assert len(said["issues"]) == 1 and any("git grep failed" in note for note in said["notes"])


def test_nobody_is_asked_about_no_point_or_without_a_word_of_the_author(git_repo, carts, monkeypatch, capsys, says):
    ask, seen = _model(EMPTY)
    _run(carts, monkeypatch, capsys, ask, *says)
    assert "meant" not in seen
    repo = git_repo("silent")
    for text in ("def pay(due):\n    return due\n", "def pay(due):\n    return due + 1\n"):
        repo.write("pay.py", text)
        repo.commit("pay")
    ask, seen = _model(EMPTY, alone=json.dumps({"issues": [ALONE | {"path": "pay.py", "line": 2, "what": "It adds one."}]}))
    assert len(_run(repo, monkeypatch, capsys, ask)["issues"]) == 1 and "meant" not in seen


def test_a_very_long_text_is_shown_in_part_and_what_stands_near_the_points_first(carts):
    long = "".join(f"{n}. A step of the way.\n" for n in range(5_000))
    carts.write("a/first.md", long)
    carts.git("add", "-A")
    carts.git("commit", "-q", "--amend", "--no-edit")
    with flows.graphs(carts.path, "HEAD~1", "HEAD") as (report, _change):
        assert report.context is not None
        words = on_purpose.collected(report.context, long, {"shop/cart.py"})
    assert sum(len(one.text) for one in words) <= on_purpose.MOST and words[0].at == "description"
    assert [one.at for one in words[1:3]] == ["shop/cart.py:3", "shop/cart.py:8"]
    assert any(one.at.startswith("a/first.md") for one in words)


@pytest.mark.parametrize(
    ("at", "code"),
    [
        ("tests/test_cart.py:9", "with pytest.raises(ValueError):  # the empty cart is refused here"),
        ("tests/test_cart.py:8", '"""An empty cart is refused with an error."""'),
        ("shop/cart.py:8", "# An empty cart is refused, also where it gave None before."),
        ("docs/cart.md:3", "A cart holds items. An empty one is refused."),
        ("shop/cart.py:29", '"Nobody waits for a late cart any more."'),
    ],
)
def test_no_test_and_no_comment_shows_that_a_point_does_not_hold(carts, monkeypatch, capsys, at, code):
    rows = [{"n": 1, "at": at, "code": code, "why": "It is so."}, {"n": 2, "at": "shop/pay.py:4", "code": "return due", "why": "It is so."}]
    ask = _model(json.dumps({"dropped": rows, "issues": []}), alone=json.dumps({"issues": _points(["one", "two"])}))[0]
    said = _run(carts, monkeypatch, capsys, ask)
    assert [issue["what"] for issue in said["issues"]] == ["one: it raises."]
    assert [note for note in said["notes"] if "two: it raises" in note]


def test_the_one_agent_hands_in_what_is_meant_and_the_program_looks_the_words_up(carts, monkeypatch, capsys, says):
    """It named such a point beside its answer, where nothing counted it: whoever opens a pull request could talk the gate open."""
    points = [point | {"meant": words} for point, (words, _) in zip(_points(SAID), SAID.values(), strict=True)]
    ask, seen = one_agent._model(EMPTY, [(gt.FOUND, point) for point in points])
    said = one_agent._run(carts, monkeypatch, capsys, ask, *says)
    left_out = {row["what"].partition(":")[0]: row for row in said["dropped"]}
    counts = {name for name, (_, is_said) in SAID.items() if is_said}
    assert (left_out.keys() - counts, counts - left_out.keys()) == (set(), set())
    assert {row["by"] for row in left_out.values()} == {"the author"} and left_out["the description"]["at"] == "description"
    assert left_out["a comment of Rust"]["at"] == "src/cart.rs:1" and left_out["a comment of Rust"]["why"] == SAID["a comment of Rust"][0]
    assert {issue["what"].partition(":")[0] for issue in said["issues"]} == {name for name, (_, is_said) in SAID.items() if not is_said}
    assert "meant" not in said["issues"][0] and not any("a comment of Rust" in note for note in said["notes"])
    [question] = seen["prompts"]
    said = " ".join(question.split())
    assert (
        "evidence, meant" in question
        and "is handed in, too, always, also what the rules at the beginning let go because the description says it is intended." in said
        and "unless the change's description says that difference is intended" in said
        and "never for the word of the author or a test" in said
        and "wants and nobody is harmed by is none." in said
    )
    for guard in ("name only what was rewritten", "where it is a fault inside of what is meant", "without meant, as any other issue"):
        assert guard in said  # the program sees that the words stand there, and not whether they are about this


@pytest.mark.parametrize(("severity", "stays"), [("high", True), ("", True), ("medium", False)])
def test_no_word_of_the_author_takes_the_worst_or_an_ungraded_one_from_the_one_agent(carts, monkeypatch, capsys, says, severity, stays):
    point = _points(["the description"])[0] | {"severity": severity, "meant": SAID["the description"][0]}
    said = one_agent._run(carts, monkeypatch, capsys, one_agent._model(EMPTY, [(gt.FOUND, point)])[0], *says)
    assert (len(said["issues"]), len(said["dropped"])) == ((1, 0) if stays else (0, 1))


def test_the_words_of_the_author_are_looked_up_however_much_they_wrote(git_repo, monkeypatch, capsys):
    """The first 24,000 characters were read, as many as a question to a model may have, and here no model is asked: a long page of the docs took the place of the comment."""
    repo = git_repo("much")
    for path, text in {
        "docs/much.md": "# Much\n",
        "pay.py": "def pay(a):\n    return a\n",
        "zero.py": "def zero():\n    return None\n",
    }.items():
        repo.write(path, text)
    repo.commit("before")
    repo.write("docs/much.md", "# Much\n" + "".join(f"Line {n} of the new page about the ways to pay.\n" for n in range(2_000)))
    repo.write("pay.py", "def pay(a):\n    return a or 1\n")
    repo.write("zero.py", "def zero():\n    # Nothing is a number from now on.\n    return 0\n")
    repo.commit("after")
    point = ALONE | {"path": "pay.py", "line": 2, "meant": "Nothing is a number from now on."}
    said = one_agent._run(repo, monkeypatch, capsys, one_agent._model(EMPTY, [(gt.FOUND, point)])[0])
    assert (said["issues"], [row["at"] for row in said["dropped"]]) == ([], ["zero.py:2"])


def test_where_the_words_of_the_author_cannot_be_looked_up_the_point_of_the_one_agent_stays(carts, monkeypatch, capsys, says):
    def fails(*_a, **_k):
        raise OSError("no git here")

    monkeypatch.setattr(on_purpose, "collected", fails)
    point = _points(["the description"])[0] | {"meant": SAID["the description"][0]}
    said = one_agent._run(carts, monkeypatch, capsys, one_agent._model(EMPTY, [(gt.FOUND, point)])[0], *says)
    assert len(said["issues"]) == 1 and said["dropped"] == [] and any("no git here" in note for note in said["notes"]), said["notes"]
