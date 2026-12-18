"""Issues are anchored on the changed line that introduces them; where they bite stays in their text (model-free)."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.review.anchor import Anchors, functions
from code_intel.review.linemap import git_diff
from code_intel.review.llm import issues_prompt

PRICING_BASE = """\
import math


def apply_discount(total, rate):
    if rate < 0:
        raise ValueError("rate")
    value = total * (1 - rate)
    return round(value, 2)


def unchanged_helper(x):
    return x * 2


def report(items):
    lines = []
    for item in items:
        lines.append(str(item))
    lines.append("end")
    lines.append("end")
    lines.append("end")
    lines.append("end")
    lines.append("end")
    lines.append("end")
    lines.append("end")
    lines.append("end")
    lines.append("end")
    lines.append("end")
    return "\\n".join(lines)
"""

# head: apply_discount may now return None (line 8 changed), report's first line changed (line 17)
PRICING_HEAD = PRICING_BASE.replace("    return round(value, 2)\n", "    return None if value < 0 else round(value, 2)\n").replace(
    "    lines = []\n", "    lines = ['start']\n"
)

CHECKOUT = """\
from shop.pricing import apply_discount


def checkout(cart):
    total = apply_discount(cart.total, cart.rate)
    return total + 1
"""


@pytest.fixture()
def shop(git_repo):
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/pricing.py", PRICING_BASE)
    repo.write("shop/checkout.py", CHECKOUT)
    repo.write("README.md", "# shop\n")
    base = repo.commit("base")
    repo.write("shop/pricing.py", PRICING_HEAD)
    repo.write("README.md", "# shop\n\nchanged\n")
    head = repo.commit("head")
    return repo, base, head


def anchors(shop) -> Anchors:
    repo, base, head = shop
    return Anchors(git_diff(repo.path, base, head), lambda p: repo.git("show", f"{head}:{p}"))


def issue(path: str, line: int | None, **more) -> dict:
    return {"path": path, "line": line, "what": "it breaks"} | more


# -- what stays ---------------------------------------------------------------------------------------------------


def test_an_issue_on_a_changed_line_stays(shop):
    i = issue("shop/pricing.py", 8)
    assert anchors(shop).place(i) == i


@pytest.mark.parametrize("line", [5, 11])  # 3 lines before and after the change on line 8: the hunk the model saw
def test_an_issue_within_the_diffs_context_stays(shop, line):
    i = issue("shop/pricing.py", line)
    assert anchors(shop).place(i) == i


def test_an_issue_in_an_unchanged_function_that_names_nothing_stays(shop):
    i = issue("shop/pricing.py", 12, what="doubles the input")  # unchanged_helper's body
    assert anchors(shop).place(i) == i


def test_an_issue_naming_two_changed_functions_stays(shop):
    i = issue("shop/checkout.py", 6, what="`apply_discount()` and pricing.report disagree")
    assert anchors(shop).place(i) == i


@pytest.mark.parametrize("what", ["the total is wrong after report runs", "the report is built twice"])
def test_a_function_named_only_in_prose_is_not_cited(shop, what):
    i = issue("shop/checkout.py", 6, what=what)  # 'report' is also an English word
    assert anchors(shop).place(i) == i


@pytest.mark.parametrize("what", ["`report` drops the header", "report(items) drops the header", "pricing.report drops it"])
def test_a_function_named_in_code_form_is_cited(shop, what):
    placed = anchors(shop).place(issue("shop/checkout.py", 6, what=what))
    assert (placed["path"], placed["line"], placed["anchored"]["rule"]) == ("shop/pricing.py", 16, "cited")


def test_an_issue_without_a_line_or_on_a_removed_line_stays(shop):
    assert anchors(shop).place(issue("shop/pricing.py", None)) == issue("shop/pricing.py", None)
    removed = issue("shop/pricing.py", 8, what="the old rounding is gone")  # line 8 is also the removed base line
    assert anchors(shop).place(removed) == removed


def test_an_issue_in_a_non_python_file_stays_even_when_it_cites_a_changed_function(shop):
    i = issue("docs/usage.md", 40, what="`apply_discount()` may now return None")
    assert anchors(shop).place(i) == i


def test_an_issue_on_the_base_side_stays(shop):
    i = issue("shop/pricing.py", 29, side="LEFT")  # off the change in head numbering, but it counts in the old file
    assert anchors(shop).place(i) == i


# -- what moves ---------------------------------------------------------------------------------------------------


def test_an_issue_off_the_change_moves_to_the_nearest_changed_line_of_its_function(shop):
    placed = anchors(shop).place(issue("shop/pricing.py", 29, what="the result always ends with 'end'"))
    assert (placed["path"], placed["line"]) == ("shop/pricing.py", 16)  # report's changed line
    assert placed["bites_at"] == {"path": "shop/pricing.py", "line": 29}
    assert placed["anchored"] == {"from": {"path": "shop/pricing.py", "line": 29}, "rule": "enclosing", "function": "report"}
    assert placed["what"] == "the result always ends with 'end' (bites at shop/pricing.py:29)"


def test_a_caller_issue_moves_to_the_changed_function_its_symbol_names(shop):
    placed = anchors(shop).place(issue("shop/checkout.py", 6, symbol="apply_discount", what="total + 1 fails on None"))
    assert (placed["path"], placed["line"]) == ("shop/pricing.py", 8)
    assert placed["anchored"]["rule"] == "cited" and placed["anchored"]["from"] == {"path": "shop/checkout.py", "line": 6}
    assert placed["what"].endswith("(bites at shop/checkout.py:6)")


def test_a_caller_issue_moves_to_the_one_changed_function_its_text_names(shop):
    placed = anchors(shop).place(
        {"path": "shop/checkout.py", "line": 6, "title": "TypeError", "body": "`apply_discount()` now returns None"}
    )
    assert (placed["path"], placed["line"]) == ("shop/pricing.py", 8)
    assert placed["body"] == "`apply_discount()` now returns None (bites at shop/checkout.py:6)"


def test_a_bites_at_the_model_gave_is_kept_in_the_text_of_an_issue_that_stays(shop):
    i = issue("shop/pricing.py", 8, bites_at={"path": "shop/checkout.py", "line": 6})
    placed = anchors(shop).place(i)
    assert (placed["path"], placed["line"]) == ("shop/pricing.py", 8)
    assert placed["what"] == "it breaks (bites at shop/checkout.py:6)"
    assert anchors(shop).place(placed) == placed  # placing twice changes nothing


# -- the parts ------------------------------------------------------------------------------------------------------


def test_functions_are_found_with_their_decorators_and_nesting():
    src = "class A:\n    @staticmethod\n    def f():\n        def g():\n            pass\n        return g\n"
    assert [(f.qualname, f.start, f.end) for f in functions("m.py", src)] == [("A.f", 2, 6), ("A.f.g", 4, 5)]
    assert functions("m.py", "def (:") == []


def test_the_innermost_changed_function_is_chosen(git_repo):
    repo = git_repo("nest")
    body = "def outer():\n    x = 1\n    def inner():\n        y = 2\n        return y\n" + "    z = 0\n" * 12 + "    return inner\n"
    repo.write("m.py", body)
    base = repo.commit("base")
    repo.write("m.py", body.replace("        y = 2\n", "        y = 3\n"))
    head = repo.commit("head")
    a = Anchors(git_diff(repo.path, base, head), lambda p: repo.git("show", f"{head}:{p}"))
    placed = a.place(issue("m.py", 18))  # in outer, 14 lines below inner's change
    assert placed["line"] == 4 and placed["anchored"]["function"] == "outer"
    assert a.place(issue("m.py", 5))["line"] == 5  # within the context of the change: stays


def test_with_anchoring_the_prompt_asks_for_the_introducing_line_and_where_it_bites(monkeypatch):
    monkeypatch.setenv("CODE_INTEL_REVIEW_ANCHOR", "1")
    text = issues_prompt(5)
    assert "the CHANGED line, inside a diff hunk, that introduces it" in text and '"bites_at"' in text
    assert '<line in the new file, or the old file for removed code>, "symbol"' not in text


def test_without_anchoring_the_prompt_is_as_before(monkeypatch):
    monkeypatch.delenv("CODE_INTEL_REVIEW_ANCHOR", raising=False)
    text = issues_prompt(5)
    assert '"line": <line in the new file, or the old file for removed code>, "symbol"' in text and "bites_at" not in text


def test_the_issues_pass_leaves_each_draw_where_the_model_put_it(shop, monkeypatch):
    """Placing is a step on the final issues. On drafts, two caller bugs citing one changed function would land on one
    line, and the merge of draws by place would keep only one of them."""
    from code_intel.review import engine, llm

    monkeypatch.setenv("CODE_INTEL_REVIEW_ANCHOR", "1")
    repo, _base, _head = shop
    answers = iter(
        [
            '{"issues": [{"path": "shop/checkout.py", "line": 1, "what": "`apply_discount()` is imported for a None"}]}',
            '{"issues": [{"path": "shop/checkout.py", "line": 6, "what": "`apply_discount()` returns None: + 1 fails"}]}',
        ]
    )
    drafts = llm.issues_pass(repo.path, engine.review(repo.path, "HEAD~1..HEAD"), lambda _p, _m: next(answers), draws=2)
    assert sorted((i["path"], i["line"]) for i in drafts.issues) == [("shop/checkout.py", 1), ("shop/checkout.py", 6)]
    assert not any("anchored" in i for i in drafts.issues)


def test_stored_drafts_are_replaced_by_the_command(shop, tmp_path: Path):
    repo, base, head = shop
    drafts = {
        "findings": [
            {"path": "shop/checkout.py", "line": 6, "title": "None", "body": "`apply_discount` returns None"},
            {"path": "shop/pricing.py", "line": 8, "title": "ok", "body": "on the change"},
        ],
        "secs": 3,
    }
    src, dst = tmp_path / "in.json", tmp_path / "out.json"
    src.write_text(json.dumps(drafts))
    out = subprocess.run(
        [sys.executable, "-m", "code_intel.review.anchor", str(repo.path), base, head, str(src), str(dst)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(out.stdout) == {"list": "findings", "issues": 2, "moved": 1, "by_rule": {"cited": 1}}
    got = json.loads(dst.read_text())
    assert got["secs"] == 3 and got["findings"][1] == drafts["findings"][1]
    assert (got["findings"][0]["path"], got["findings"][0]["line"]) == ("shop/pricing.py", 8)


def test_in_a_review_output_the_command_places_the_answer_not_the_graph_findings(shop, tmp_path: Path):
    """A ``code-intel review --format json`` output has both lists: ``findings`` are code-intel's graph findings, and
    ``issues`` the review's answer, which is what a reader sees and a judge scores."""
    repo, base, head = shop
    caller = {"path": "shop/checkout.py", "line": 6, "what": "`apply_discount()` returns None: + 1 fails"}
    review = {"verdict": "x", "findings": [dict(caller)], "issues": [dict(caller)], "pre_existing": [dict(caller)]}
    src, dst = tmp_path / "review.json", tmp_path / "out.json"
    src.write_text(json.dumps(review))
    out = subprocess.run(
        [sys.executable, "-m", "code_intel.review.anchor", str(repo.path), base, head, str(src), str(dst)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(out.stdout) == {"list": "issues", "issues": 1, "moved": 1, "by_rule": {"cited": 1}}
    got = json.loads(dst.read_text())
    assert (got["issues"][0]["path"], got["issues"][0]["line"]) == ("shop/pricing.py", 8)
    assert got["findings"] == [caller] and got["pre_existing"] == [caller] and got["verdict"] == "x"


def test_a_bare_list_of_drafts_is_placed(shop, tmp_path: Path):
    repo, base, head = shop
    src, dst = tmp_path / "in.json", tmp_path / "out.json"
    src.write_text(json.dumps([{"path": "shop/checkout.py", "line": 6, "what": "`apply_discount()` returns None"}]))
    out = subprocess.run(
        [sys.executable, "-m", "code_intel.review.anchor", str(repo.path), base, head, str(src), str(dst)],
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(out.stdout)["list"] == "" and json.loads(dst.read_text())[0]["line"] == 8


# -- the rules that pick a line -------------------------------------------------------------------------------------

FAR = "def far(a):\n" + "".join(f"    x{i} = a + {i}\n" for i in range(1, 12)) + "    return a\n"  # lines 1-13
NEST = (
    "\n\ndef nest():\n    k = 0\n    def inner():\n"  # lines 14-18: nest starts at 16, inner at 18
    + "".join(f"        m{i} = {i}\n" for i in range(1, 11))  # lines 19-28
    + "        return 1\n"  # 29
    + "".join(f"    k{i} = {i}\n" for i in range(1, 4))  # lines 30-32
    + "    return inner\n"  # 33
)
TRIMMED = "def trimmed(v):\n    v += 1\n" + "".join(f"    v{i} = {i}\n" for i in range(1, 15)) + "    return v\n"  # 1-17


@pytest.fixture()
def multi(git_repo):
    repo = git_repo("multi")
    repo.write("m.py", FAR + NEST)
    repo.write("r.py", TRIMMED)
    repo.write("c.py", "from m import far\n\n\nprint(far(1))\n")
    base = repo.commit("base")
    head_m = (FAR + NEST).replace("    x2 = a + 2\n", "    x2 = a + 20\n").replace("    x11 = a + 11\n", "    x11 = a + 110\n")
    head_m = head_m.replace("        m1 = 1\n", "        m1 = 10\n").replace("    k3 = 3\n", "    k3 = 30\n")
    repo.write("m.py", head_m)  # far changed at lines 3 and 12; inner at 19; nest (outside inner) at 32
    repo.write("r.py", "def trimmed(v):\n    v += 1\n    return v\n")  # base lines 3-16 removed
    head = repo.commit("head")
    return Anchors(git_diff(repo.path, base, head), lambda p: repo.git("show", f"{head}:{p}"))


def test_the_nearest_changed_line_of_the_function_is_taken_not_its_first(multi):
    assert multi.place(issue("m.py", 8))["line"] == 12  # 5 from line 3, 4 from line 12; off both hunks


def test_three_lines_of_context_count_as_the_hunk_and_four_do_not(multi):
    assert "anchored" not in multi.place(issue("m.py", 9))  # 3 from line 12
    assert multi.place(issue("m.py", 7))["line"] == 3  # 4 from line 3, 5 from line 12


def test_an_issue_in_a_changed_inner_function_moves_within_it(multi):
    placed = multi.place(issue("m.py", 27))  # in inner: 8 from its change on 19, 5 from nest's change on 32
    assert placed["line"] == 19 and placed["anchored"]["function"] == "nest.inner"


def test_a_cited_function_is_anchored_on_its_first_changed_line(multi):
    placed = multi.place(issue("c.py", 4, symbol="far", what="prints a wrong number"))
    assert (placed["path"], placed["line"], placed["anchored"]["rule"]) == ("m.py", 3, "cited")


def test_a_moved_issue_keeps_the_bites_at_the_model_gave(multi):
    placed = multi.place(issue("m.py", 8, bites_at={"path": "c.py", "line": 4}))
    assert placed["line"] == 12 and placed["bites_at"] == {"path": "c.py", "line": 4}
    assert placed["anchored"]["from"] == {"path": "m.py", "line": 8} and placed["what"].endswith("(bites at c.py:4)")


def test_an_issue_on_removed_code_stays_even_far_from_where_the_removal_is(multi):
    removed = issue("r.py", 14, what="the removed assignments in `trimmed` were needed")  # base line 14 was removed
    assert multi.place(removed) == removed


@pytest.mark.parametrize("line", [18, 19])  # base lines 3-16 were removed: 18 and 19 are within the diff's context
def test_an_issue_near_removed_code_stays(multi, line):
    near = issue("r.py", line, what="`trimmed` lost its assignments")
    assert multi.place(near) == near


def test_an_issue_further_from_removed_code_than_the_context_may_move(multi):
    far = issue("r.py", 20, what="`trimmed` lost its assignments")  # 4 below base line 16; not in head's 3-line file
    assert (multi.place(far)["line"], multi.place(far)["anchored"]["rule"]) == (2, "cited")
