"""Facts a model review cites: callers to depth 2 and selected tests per changed symbol, and with ``--run-tests`` the
regressions and the changed results, each with a stable id, a kind and whether code-intel proved it."""

from __future__ import annotations

import json

from click.testing import CliRunner

from code_intel.qa import test_runs
from code_intel.qa.test_runs import run_selected_tests
from code_intel.review.checks import Context
from code_intel.review.cli import review_command
from code_intel.review.engine import review
from code_intel.review.facts import as_lines, block_layout, caller_facts, cited_code, evidence_block, history_facts
from code_intel.review.model import Report

CART = "def total(items):\n    return sum(items)\n"
API = "from shop.cart import total\n\n\ndef checkout(items):\n    return total(items) + 1\n"
WEB = "from shop.api import checkout\n\n\ndef handle(req):\n    return checkout(req)\n"
TESTS = "from shop.cart import total\n\n\ndef test_total():\n    assert total([1, 2]) >= 3\n"


def _shop(git_repo, tests: str = TESTS):
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", CART)
    repo.write("shop/api.py", API)
    repo.write("shop/web.py", WEB)
    repo.write("tests/test_cart.py", tests)
    repo.commit("base")
    return repo


def _changed(repo, cart: str):
    repo.write("shop/cart.py", cart)
    repo.commit("change total")
    return review(repo.path, "HEAD~1..HEAD")


def _ran(git_repo, cart: str):
    repo = _shop(git_repo)
    return run_selected_tests(_changed(repo, cart), repo.path, runner=test_runs.LocalTests())


def _by_id(report) -> dict:
    return {f.id: f for f in report.facts}


def test_callers_to_depth_2_are_facts_nearest_first_with_where_they_sit(git_repo):
    report = _changed(_shop(git_repo), CART.replace("sum(items)", "sum(items) * 2"))
    callers = [f for f in report.facts if f.kind == "caller"]
    assert [f.id for f in callers] == ["caller:shop/api.py:5", "caller:shop/web.py:5"]
    one, two = callers
    assert (one.fact, one.text, one.proof) == ("caller, 1 hop, outside the diff", "return total(items) + 1", False)
    assert two.fact.startswith("caller, 2 hops, through checkout")
    assert all(f.symbol.split(":")[-2] == "total" for f in callers)


def test_only_the_nearest_callers_are_listed(git_repo):
    report = _changed(_shop(git_repo), CART.replace("sum(items)", "sum(items) * 2"))
    ctx: Context = report.context
    sid = next(c.id for c in report.changed if c.name == "total")
    assert [f.id for f in caller_facts(ctx, sid, set(), limit=1)] == ["caller:shop/api.py:5"]


def test_a_call_that_no_longer_binds_is_proof(git_repo):
    report = _changed(_shop(git_repo), "def total(items, tax):\n    return sum(items) + tax\n")
    assert any(f.rule == "broken-call" for f in report.findings)
    fact = _by_id(report)["caller:shop/api.py:5"]
    assert fact.proof and "no longer binds" in fact.fact


def test_the_selected_tests_are_facts(git_repo):
    report = _changed(_shop(git_repo), CART.replace("sum(items)", "sum(items) * 2"))
    fact = _by_id(report)["test:tests/test_cart.py::test_total"]
    assert (fact.kind, fact.path, fact.proof) == ("test", "tests/test_cart.py", False)


def test_a_regression_is_a_proven_test_fact(git_repo):
    runs = _ran(git_repo, CART.replace("sum(items)", "sum(items) - 1"))
    [fact] = [f for f in runs.facts if f.id.startswith("test:")]
    assert (fact.id, fact.proof, fact.fact) == ("test:tests/test_cart.py::test_total", True, "passed at the base, fails at the head")


def test_same_inputs_different_result_is_a_fact_even_when_the_tests_pass(git_repo):
    runs = _ran(git_repo, CART.replace("sum(items)", "sum(items) + 1"))
    assert runs.findings == []  # the test only asks for >= 3
    [fact] = runs.facts
    assert (fact.id, fact.kind, fact.proof) == ("result:shop/cart.py::total", "test", False)
    assert "items=[1, 2] -> base 3 | head 4" == fact.text
    assert fact.fact.startswith("same inputs, different result in 1 of 1 input(s)")


def test_a_test_that_cannot_import_the_change_any_more_is_a_regression(git_repo):
    runs = _ran(git_repo, "def grand_total(items):\n    return sum(items)\n")
    [f] = runs.findings
    assert f.tests == ["tests/test_cart.py::test_total"] and "fails to import at the head" in f.message


def test_on_a_large_repository_tests_that_cannot_run_at_the_head_skip_the_base_and_say_so(git_repo, monkeypatch):
    repo = _shop(git_repo)
    report = _changed(repo, "def grand_total(items):\n    return sum(items)\n")
    sides = []
    real = test_runs.run_tests
    monkeypatch.setattr(test_runs, "run_tests", lambda *a, **k: sides.append(a[1]) or real(*a, **k))
    monkeypatch.setattr(test_runs, "BIG_REPO", 0)
    monkeypatch.setattr(test_runs.Run, "crashed", property(lambda self: True))  # as if every file failed to import
    runs = run_selected_tests(report, repo.path, runner=test_runs.LocalTests())
    assert sides == [report.head_sha] and runs.findings == []
    assert runs.notes[0].startswith("TESTS DID NOT RUN") and "broken an import" in runs.notes[0]


def test_review_json_carries_the_facts_and_run_tests_adds_its_own(git_repo):
    repo = _shop(git_repo)
    repo.write("shop/cart.py", CART.replace("sum(items)", "sum(items) - 1"))
    repo.commit("off by one")
    args = ["HEAD~1..HEAD", "--repo", str(repo.path), "--format", "json", "--no-cache", "--no-model"]
    plain = json.loads(CliRunner().invoke(review_command, args).output)
    ran = json.loads(CliRunner().invoke(review_command, [*args, "--run-tests-here"]).stdout)
    ids = {f["id"]: f for f in plain["facts"]}
    assert set(ids) >= {"caller:shop/api.py:5", "caller:shop/web.py:5", "test:tests/test_cart.py::test_total"}
    assert set(ids["caller:shop/api.py:5"]) == {"id", "kind", "symbol", "path", "line", "text", "fact", "proof"}
    test = next(f for f in ran["facts"] if f["id"] == "test:tests/test_cart.py::test_total")
    assert test["proof"] and len([f for f in ran["facts"] if f["id"] == test["id"]]) == 1
    assert any(n.startswith("--run-tests-here: 1 selected test(s)") for n in ran["notes"])


def test_facts_read_as_one_line_each_with_the_id_first(git_repo):
    report = _changed(_shop(git_repo), "def total(items, tax):\n    return sum(items) + tax\n")
    line = next(x for x in as_lines(report.facts) if x.startswith("[caller:shop/api.py:5]"))
    assert "(PROOF)" in line and line.endswith(": return total(items) + 1")


def test_callees_to_depth_2_are_facts_at_their_definitions(git_repo):
    repo = _shop(git_repo)
    repo.write("shop/api.py", API.replace("total(items) + 1", "total(items) + 2"))
    repo.commit("checkout adds 2")
    report = review(repo.path, "HEAD~1..HEAD")
    callee = _by_id(report)["callee:shop/cart.py:1"]
    assert (callee.kind, callee.fact, callee.text) == ("callee", "callee, 1 hop", "def total(items):")


def test_the_evidence_block_ranks_proofs_then_direct_callers_and_caps_the_entries(git_repo):
    report = _changed(_shop(git_repo), "def total(items, tax):\n    return sum(items) + tax\n")
    lines = evidence_block(report, cap=1).splitlines()
    assert lines[0].startswith("CODE OUTSIDE THE DIFF THAT DEPENDS ON THIS CHANGE (code-intel; 1 of ")
    assert lines[1].startswith("[caller:shop/api.py:5]") and "(PROOF)" in lines[1]
    assert lines[-1].startswith("For each listed caller, check it still holds under the new behaviour")
    assert not any(x.startswith("[") for x in lines[2:])


def test_callers_come_with_their_code_around_the_call_within_a_budget(git_repo):
    report = _changed(_shop(git_repo), CART.replace("sum(items)", "sum(items) * 2"))
    block = evidence_block(report)
    assert "    >     5 |     return total(items) + 1" in block  # the call, marked
    assert "          1 | from shop.cart import total" in block  # up to 8 lines before it
    assert "    >     1 | def total(items):" not in block  # tests and the changed symbol itself carry no code
    assert evidence_block(report, budget=0).count(" | ") == 0


def test_a_changed_function_with_no_caller_or_test_in_the_graph_is_unknown_not_none(git_repo):
    repo = _shop(git_repo)
    repo.write("shop/web.py", WEB.replace("checkout(req)", "checkout(req or [])"))
    repo.commit("handle an empty request")
    block = evidence_block(review(repo.path, "HEAD~1..HEAD"))
    assert "UNKNOWN FROM THE GRAPH: shop/web.py:4 handle has no caller and no selected test in the graph." in block
    assert "treat them as unknown, not as none" in block


def test_a_change_with_no_code_symbol_says_the_graph_has_nothing_to_say():
    assert "touches no function or class code-intel indexes" in evidence_block(Report("a", "b", "a", "b"))


def test_a_constructor_is_called_through_its_class(git_repo):
    repo = git_repo("shop")
    repo.write("shop/__init__.py", "")
    repo.write("shop/cart.py", "class Cart:\n    def __init__(self, items):\n        self.items = items\n")
    repo.write("shop/api.py", "from shop.cart import Cart\n\n\ndef make(items):\n    return Cart(items)\n")
    repo.commit("base")
    repo.write("shop/cart.py", "class Cart:\n    def __init__(self, items):\n        self.items = list(items)\n")
    repo.commit("copy the items")
    report = review(repo.path, "HEAD~1..HEAD")
    assert "caller:shop/api.py:5" in _by_id(report)
    assert "__init__ has no caller" not in evidence_block(report)


def test_a_model_without_tools_is_told_to_judge_from_the_code_shown(git_repo):
    report = _changed(_shop(git_repo), CART.replace("sum(items)", "sum(items) * 2"))
    agent, call = evidence_block(report).splitlines()[-1], evidence_block(report, tools=False).splitlines()[-1]
    assert "open the file" in agent
    assert "open the file" not in call and "from the code shown here" in call


def test_a_verifier_gets_the_code_behind_the_cited_ids_and_unknown_ids_are_said_to_be_unknown(git_repo):
    report = _changed(_shop(git_repo), CART.replace("sum(items)", "sum(items) * 2"))
    text = cited_code(report, ["caller:shop/api.py:5", "caller:shop/api.py:5", "caller:nowhere.py:1"])
    assert text.count("[caller:shop/api.py:5]") == 1 and "    >     5 |     return total(items) + 1" in text
    assert text.endswith("[caller:nowhere.py:1] not a code-intel fact of this change")


def _fix_then_undo(git_repo, fix_subject: str, date: str | None = None):
    repo = _shop(git_repo)
    repo.write("shop/cart.py", "def total(items):\n    if items is None:\n        return 0\n    return sum(items)\n")
    repo.commit(fix_subject, date=date)
    repo.write("README.md", "shop\n")
    repo.commit("readme")  # the base: dated now, so the fix's age is its age before the base
    repo.write("shop/cart.py", CART)
    repo.commit("simplify total")
    return repo, review(repo.path, "HEAD~1..HEAD")


def test_a_recent_fix_this_change_deletes_is_a_history_fact(git_repo):
    repo, report = _fix_then_undo(git_repo, "fix: total crashed on None (#12)")
    [fact] = history_facts(repo.path, report)
    assert (fact.kind, fact.path, fact.line, fact.text) == ("history", "shop/cart.py", 2, "fix: total crashed on None (#12)")
    assert fact.id.startswith("fix:") and "this change deletes 2 of its lines" in fact.fact
    assert fact.id not in {f.id for f in report.facts}  # only when asked: the default block is unchanged


def test_a_deleted_line_that_was_not_a_fix_or_is_old_is_not_history(git_repo):
    repo, report = _fix_then_undo(git_repo, "add a None default")
    assert history_facts(repo.path, report) == []
    repo, report = _fix_then_undo(git_repo, "fix: None", date="2001-01-01T00:00:00")
    assert history_facts(repo.path, report, days=30) == []


def test_the_block_layout_says_where_each_fact_sits_and_what_code_it_shows(git_repo):
    report = _changed(_shop(git_repo), CART.replace("sum(items)", "sum(items) * 2"))
    layout = block_layout(report, code_entries=1)
    assert [p.rank for p in layout] == list(range(len(report.facts)))
    first, rest = layout[0], layout[1:]
    assert first.fact.id == "caller:shop/api.py:5" and any(">" in c for c in first.code)
    assert all(p.code == () for p in rest)  # past the code entries: listed, no code
