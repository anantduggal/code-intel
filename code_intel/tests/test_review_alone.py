"""The first step of a review: a model has the pull request, and nothing of the project beside it and nothing of ours."""

from __future__ import annotations

import json

import pytest

from code_intel.review import alone
from code_intel.review.engine import review
from code_intel.review.llm import cut_in, diff_text, parse_issues, unread_in
from code_intel.review.replies import object_of, repaired
from code_intel.review.whole import Whole


def test_the_changed_files_stand_below_the_diff_whole_the_shortest_first_and_no_other(git_repo):
    repo = git_repo("shop")
    files = {"long.py": "".join(f"x{n} = {n}\n" for n in range(60)), "short.py": "a = 1\n", "gone.py": "b = 2\n", "other.py": "c = 3\n"}
    for path, text in files.items():
        repo.write(path, text)
    (repo.path / "logo.png").write_bytes(b"\x89PNG\0\0one")
    repo.write("uv.lock", "one\n")
    repo.commit("a shop")
    repo.write("long.py", files["long.py"].replace("x7 = 7", "x7 = 8"))
    repo.write("short.py", "a = 2\r\nd = 4\n")
    repo.remove("gone.py")
    (repo.path / "logo.png").write_bytes(b"\x89PNG\0\0two")
    repo.write("uv.lock", "two\n")
    repo.commit("a change")
    report, change = review(repo.path, "HEAD~1..HEAD", graphs=False), diff_text(repo.path, "HEAD~1", "HEAD")
    asked = alone.questions(repo.path, report, change, "  ", "gpt-6.2-sol")
    [text] = asked.texts
    assert text.partition("## What the author says\n")[2].startswith("(nothing)\n\n## The diff\ndiff --git ")
    assert "\n## short.py, whole, after the change\n1 | a = 2\n2 | d = 4\n\n## long.py, whole, after the change\n1 | x0 = 0\n" in text, text
    assert text.count(", whole, after the change\n") == 2 and asked.shown == {"short.py", "long.py"} and "c = 3" not in text
    assert "+two" in text and asked.whole.unread == {}


def test_a_change_that_no_question_holds_is_asked_about_in_parts_and_every_answer_counts(git_repo, monkeypatch):
    repo = git_repo("shop")
    repo.write("a.py", "x = 1\n")
    repo.commit("before")
    for name in ("b", "c"):
        repo.write(f"{name}.py", "".join(f"{name}{n} = {n}\n" for n in range(400)))
    repo.commit("after")
    monkeypatch.setattr(alone, "room", lambda _model: 7_000)
    report = review(repo.path, "HEAD~1..HEAD", graphs=False)
    asked = alone.questions(repo.path, report, diff_text(repo.path, "HEAD~1", "HEAD"), "", "m")
    assert len(asked.texts) == 2 and all("The diff is too long for one review" in text or "other" in text for text in asked.texts)
    answers = [json.dumps({"issues": [{"path": f"{name}.py", "line": 1, "what": name}]}) for name in ("b", "c")]
    said = alone.answers(asked, "m", lambda prompt, _model: answers["+c1 = 1" in prompt])
    assert [issue.what for issue in alone.issues(said, report, repo.path, "m")] == ["b", "c"]

    both = [
        json.dumps({"issues": [{"path": "b.py", "line": n, "what": what}]}) for n, what in ((3, "It is None."), (4, "It has no value."))
    ]
    found = alone.issues(
        both, report, repo.path, "m"
    )  # two faults can lie a line apart, and no reader saw both: what is one says a later step
    assert [(one.line, one.what) for one in found] == [(3, "It is None."), (4, "It has no value.")]
    [one] = alone.issues([both[0], both[0]], report, repo.path, "m")
    assert (one.line, one.what, one.also) == (3, "It is None.", [])

    def one_fails(prompt: str, _model: str) -> str:
        return answers[0] if "+b1 = 1" in prompt else "no answer"

    problems, notes = unread_in(asked.whole, [half := alone.answers(asked, "m", one_fails)])
    assert (
        half[0] == answers[0]
        and notes == []
        and len(problems) == 1
        and problems[0].startswith("not read: c.py (the model could not answer")
    )
    with pytest.raises(Exception, match="cannot be read"):
        alone.answers(asked, "m", lambda _prompt, _model: "no answer")


ROW = '{"issues":[{"path":"a.py","line":3,"what":"a \\"b\\" ]","evidence":["x"]}'


@pytest.mark.parametrize(
    ("answer", "many"),
    [
        (f"{ROW}]}}", 1),
        (ROW, 1),  # two of sixteen real answers ended one bracket too early
        (f"{ROW}]", 1),
        (f"Here: {ROW}]}} done", 1),
        (f"{ROW},{ROW[11:]}", 2),
        ('{"issues":[]}', 0),
        ('{"issues":[', 0),
        (ROW[:20], 0),
        (f'{ROW},{{"what":"cut', 1),
        (f"{ROW},", 1),
        ('{"issues":[{"what":"a","line":12', 0),  # of 123, say
        ("", 0),
        ("no", 0),
    ],
)
def test_an_answer_that_lacks_only_its_last_brackets_is_read(answer, many):
    """Of one that breaks off inside of a sentence or behind a comma, the finished ones are read: nobody knows how many it lacks."""
    assert len(parse_issues(answer)) == many


ONE = '{"path":"a.py","line":3,"what":"one ] } \\" {","evidence":["x"]}'
TWO = '{"path":"b.py","line":b4,"what":"two","evidence":["y","z"]}'
#: How an answer with two points can end, how many of them can be read, and whether that is all of it. The second one was the end of a real answer, and cost its review.
ENDS = {
    "whole": (f'{{"issues":[{ONE},{TWO}]}}', 2, True),
    "the list is open before the last brace": (f'{{"issues":[{ONE},{TWO} }}', 2, True),
    "the last brace is missing": (f'{{"issues":[{ONE},{TWO}]', 2, True),
    "and the bracket before it": (f'{{"issues":[{ONE},{TWO}', 2, True),
    "a list inside of a point is open": (f'{{"issues":[{ONE},{TWO[:-2]}}}]}}', 2, True),
    "the last point is open": (f'{{"issues":[{ONE},{TWO[:-1]}]}}', 2, True),
    "one bracket too many": (f'{{"issues":[{ONE},{TWO}]]}}', 2, False),
    "text around it": (f'I looked at {{x}} and {{"a": 1}}. {{"issues":[{ONE},{TWO} }} That is all.', 2, True),
    "cut behind a list inside of a point": (f'{{"issues":[{ONE},{TWO},{{"path":"c.py","evidence":["x"]', 2, False),
    "a key behind an open list": (f'{{"issues":[{ONE},{TWO}, "same":[1]}}', 2, False),
    "a list of points alone, and it is open": (f"[{ONE},{TWO}", 2, True),
    "a list of points alone, cut in a sentence": (f'Here:\\n[{ONE},{TWO},{{"path":"c.py","what":"th', 2, False),
    "whole, and a brace in the text behind it": (f'{{"issues":[{ONE},{TWO}]}} That is {{"all', 2, None),
    "cut in a sentence": (f'{{"issues":[{ONE},{TWO},{{"path":"c.py","line":5,"what":"thr', 2, False),
    "cut in a sentence, and a bracket is missing": (f'{{"issues":[{ONE},{TWO[:-2]}}},{{"path":"c.py","line":5,"what":"thr', 2, False),
    "cut behind a comma": (f'{{"issues":[{ONE},{TWO},', 2, False),
    "cut in a number": (f'{{"issues":[{ONE},{TWO},{{"path":"c.py","line":1', 2, False),
    "a quote in a sentence that is not marked": (f'{{"issues":[{ONE},{TWO},{{"path":"c.py","line":5,"what":"the "x" of it"}}]}}', 2, False),
    "cut in the first point": ('{"issues":[{"path":"a.py","line":3,"what":"on', 0, False),
    "cut before the first point": ('{"issues":[', 0, False),
    "no JSON": ("I looked at the change. It is fine.", 0, False),
    "nothing": ("", 0, False),
}


@pytest.mark.parametrize(("answer", "many", "is_all"), ENDS.values(), ids=ENDS)
def test_the_finished_points_of_an_answer_are_read_whatever_its_end_looks_like(answer, many, is_all):
    """Only brackets are put in, and never a word: what the answer breaks off in is left out, and that is told."""
    rows = alone._rows(answer)
    assert [(row["what"], row["line"]) for row in rows or ()] == [('one ] } " {', 3), ("two", "b4")][:many] and (rows is None) == (
        many == 0
    )
    told = "the model's answer is cut off or broken: 2 points are finished and stand here, there can be more"
    assert cut_in(Whole(["the diff"], [["a.py"]]), [[answer]]) == ([told] if many and is_all is False else [])


@pytest.mark.parametrize(
    "words", ["", 'It calls `post({"a": 1`, which is cut. ', 'It has `rows = [{"id": 1}, `. ', '`{"issues": ` is the form. ']
)
@pytest.mark.parametrize("behind", ["", "\n\nThat is all.\n\n\n\n"], ids=["nothing behind it", "empty lines behind it"])
def test_the_words_around_a_whole_answer_break_nothing(words, behind):
    """Before it there can be half an object, and behind it empty lines."""
    answer = (
        words + json.dumps({"issues": [{"path": "a.py", "line": 3, "what": "one"}, {"path": "b.py", "line": 4, "what": "two"}]}) + behind
    )
    assert [row["what"] for row in alone._rows(answer) or ()] == ["one", "two"] and cut_in(
        Whole(["the diff"], [["a.py"]]), [[answer]]
    ) == []


def test_of_an_answer_with_several_lists_all_that_is_finished_is_there():
    said = '{"leads":[{"n":1,"holds":false},{"n":2}],"same":[],"issues":[{"path":"a.py","what":"one"},{"path":"b.py","wh'
    assert object_of(repaired(said)[0]) == {
        "leads": [{"n": 1, "holds": False}, {"n": 2}],
        "same": [],
        "issues": [{"path": "a.py", "what": "one"}],
    }
    assert object_of(repaired(said[:38])[0]) == {"leads": [{"n": 1, "holds": False}]} and repaired(said[:20]) == ("", False)
