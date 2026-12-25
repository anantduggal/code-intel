"""A model names the places its claim rests on, and the review puts the code beside each."""

from __future__ import annotations

import pytest

from code_intel.review.cited import placed, sides
from code_intel.review.engine import review
from code_intel.review.issues import as_said
from code_intel.review.render import issue_comment, render_answer, render_answer_markdown

HEAD = {"shop/api.py": ["import x", "", "def checkout(items):", "    return total(items) + 1"], "app/[id]/page.ts": ["export const a = 1"]}
BASE = {"shop/api.py": ["def checkout(items):", "    return total(items)"]}


def _lines(side, path):
    return (HEAD if side == "head" else BASE).get(path, [])


@pytest.mark.parametrize(
    "said, row",
    [
        ("callee shop/api.py:3 checkout", ("callee", "shop/api.py", 3, "def checkout(items):", None)),
        ("diff shop/api.py:b2 checkout", ("diff", "shop/api.py", 2, "return total(items)", None)),
        ("diff app/[id]/page.ts:1", ("diff", "app/[id]/page.ts", 1, "export const a = 1", None)),
        ("`shop/api.py:4`", ("diff", "shop/api.py", 4, "return total(items) + 1", None)),
        ("diff shop/api.py:99", ("diff", "shop/api.py", 99, "", None)),  # no such line: no code is made up for it
        ("the cart is empty", ("diff", "", None, "the cart is empty", None)),
    ],
)
def test_a_place_gets_the_code_that_stands_there(said, row):
    evidence = placed({"what": "w", "evidence": [said]}, _lines)["evidence"]
    assert isinstance(evidence, list)
    [e] = evidence
    assert (e["kind"], e["path"], e["line"], e["text"], e.get("fact")) == row


def test_evidence_with_copied_code_is_left_as_it_is():
    claim = {"what": "w", "evidence": [{"kind": "diff", "path": "a.py", "line": 1, "text": "x"}]}
    assert placed(claim, _lines) is claim and placed({"what": "w"}, _lines) == {"what": "w"}


@pytest.mark.parametrize("graphs", [True, False])
def test_both_sides_are_read_with_the_graph_and_without_it(git_repo, graphs):
    repo = git_repo("sides")
    for value in (0, 1):
        repo.write("a.py", f"def a():\n    return {value}\n")
        repo.commit(str(value))
    report = review(repo.path, "HEAD~1..HEAD", graphs=graphs)
    if not graphs:
        report.context = None
    lines_of = sides(report, repo.path)
    assert (lines_of("head", "a.py")[1], lines_of("base", "a.py")[1], lines_of("head", "none.py")) == ("    return 1", "    return 0", [])


@pytest.mark.parametrize("spec", ["HEAD~1..HEAD", None], ids=["commits", "not committed"])
def test_without_the_graph_lines_have_the_numbers_that_git_gives_them(git_repo, spec):
    repo = git_repo("numbers")
    repo.write("a.py", "x = 1\n")
    repo.commit("one")
    (repo.path / "a.py").write_bytes(b"x = 1\r\n\x0c\r\ny = '\x0c'\r\nz = 3\rw = 4\r\n")
    (repo.path / "empty.py").write_bytes(b"")
    if spec:
        repo.commit("two")
    lines_of = sides(review(repo.path, spec, graphs=False), repo.path)
    # a lone carriage return is shown as a character: in a terminal it would write the rest of the line over its beginning
    assert lines_of("head", "a.py") == ["x = 1", "\x0c", "y = '\x0c'", "z = 3␍w = 4"]
    assert (lines_of("base", "a.py"), lines_of("head", "empty.py"), lines_of("head", "gone.py")) == (["x = 1"], [], [])


def test_a_line_of_the_old_file_is_shown_as_one_wherever_an_issue_is(git_repo):
    """The head has another line 2: without the mark a reader finds an empty line where the review quotes code."""
    repo = git_repo("old-line")
    for lines in (BASE, HEAD):
        repo.write("shop/api.py", "\n".join(lines["shop/api.py"]) + "\n")
        repo.commit("api")
    report = review(repo.path, "HEAD~1..HEAD", graphs=False)
    evidence = ["diff shop/api.py:b2 checkout", "diff shop/api.py:4 checkout"]
    said: dict[str, object] = {"path": "shop/api.py", "line": 4, "what": "w", "evidence": evidence}
    answer = as_said(report, [placed(said, sides(report, repo.path))], "a model")
    [issue] = answer.issues
    old, new = issue.to_dict()["evidence"]
    assert (old["line"], old["text"], old["side"]) == (2, "return total(items)", "LEFT")
    assert (new["line"], new["text"], "side" in new) == (4, "return total(items) + 1", False)
    assert "diff    shop/api.py:2 (before) `checkout`: return total(items)\n" in render_answer(report, answer)
    in_markdown = (
        "- diff `shop/api.py:2` (before) `checkout`: `return total(items)`\n- diff `shop/api.py:4` `checkout`: `return total(items) + 1`"
    )
    assert in_markdown in issue_comment(issue) and in_markdown in render_answer_markdown(report, answer)
