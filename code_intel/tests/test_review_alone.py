"""The first step of a review: a model has the pull request, and nothing of the project beside it and nothing of ours."""

from __future__ import annotations

import json

import pytest

from code_intel.review import alone
from code_intel.review.engine import review
from code_intel.review.llm import diff_text, parse_issues, unread_in
from code_intel.review.replies import with_its_end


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
    [one] = alone.issues(both, report, repo.path, "m")  # what two parts say of one place is one, with the words of both
    assert "It is None." in one.what + str(one.to_dict()) and "It has no value." in str(one.to_dict())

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
        (f'{ROW},{{"what":"cut', 0),
        (f"{ROW},", 0),
        ('{"issues":[{"what":"a","line":12', 0),  # of 123, say
        ("", 0),
        ("no", 0),
    ],
)
def test_an_answer_that_lacks_only_its_last_brackets_is_read(answer, many):
    """One that breaks off inside of a sentence or behind a comma lacks more than that: nobody knows how much."""
    assert len(parse_issues(answer)) == many
    assert with_its_end(f"{ROW}]}}") == f"{ROW}]}}"
