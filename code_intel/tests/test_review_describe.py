"""Description vs diff: the claims of a pull request's description, checked against the diff and both graphs."""

from __future__ import annotations

import json
import time

import pytest

from code_intel.review.checks import ALL_CHECKS
from code_intel.review.describe import Ancestry, check_description, parse, sentences, why_of_lines
from code_intel.review.engine import review
from code_intel.tests import test_review_checks as base
from code_intel.tests.test_review_checks import _change

shop = base.shop
cart_pr = base.cart_pr


def _desc(report, text: str, repo=None):
    return check_description(report, parse(text, "test"), repo=repo)


def _rules(findings, min_sev=("error", "warning")):
    return sorted({(f.rule, f.severity) for f in findings if f.severity in min_sev})


def _break_round_price(shop):
    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    return review(shop.path, "HEAD~1..HEAD")


# ── reading claims ───────────────────────────────────────────────────────────


def test_claims_are_read_from_sentences_not_from_templates_or_code():
    d = parse("refactor(pricing): tidy up\n\n<!-- Describe the change. No behaviour change? -->\n"
              "- Pure refactor of `Cart.total`.\n- Renames `round_price` to `round_money`.\n"
              "- Removes `legacy_total()`.\n- Adds tests in tests/test_orders.py.\n"
              "- Does not change `apply_discount`.\n```\nno functional change\n```\n> no behavior change (quoted)\n",
              "pr")
    kinds = [c.kind for c in d.claims]
    assert kinds.count("no-behaviour-change") == 2  # the conventional-commit title and the sentence; not the comment
    assert {"rename", "remove", "tests", "does-not-change"} <= set(kinds)
    rename = next(c for c in d.claims if c.kind == "rename")
    assert (rename.targets, rename.new_name) == (["round_price"], "round_money")
    assert next(c for c in d.claims if c.kind == "remove").targets == ["legacy_total"]
    assert next(c for c in d.claims if c.kind == "does-not-change").targets == ["apply_discount"]
    assert next(c for c in d.claims if c.kind == "tests").targets == ["tests/test_orders.py"]
    assert sentences("One. Two `x`.\n* three") == ["One.", "Two `x`.", "three"]


# ── the three ways a description goes wrong ─────────────────────────────────


def test_a_description_that_lies_about_behaviour(shop):
    report = _break_round_price(shop)
    found = _desc(report, "Refactor the pricing helpers. No behaviour change.")
    [f] = [f for f in found if f.rule == "description-contradiction"]
    assert f.severity == "error" and "broken-call" in f.message  # the calls now raise TypeError
    assert f.evidence[0].note == "the description says: \u201cNo behaviour change.\u201d"
    from code_intel.pr.review_post import comment_body

    assert "No behaviour change." in comment_body(f.to_dict())  # the sentence survives into the GitHub comment


def test_a_description_that_omits_the_breaking_change(shop):
    report = _break_round_price(shop)
    found = _desc(report, "Tidy the `apply_discount` docstring.")
    [f] = [f for f in found if f.rule == "description-unclaimed-change"]
    assert f.severity == "warning" and "round_price" in f.title and "broken-call" in f.message


def test_an_honest_description_is_quiet(shop):
    report = _break_round_price(shop)
    found = _desc(report, "`round_price` takes the number of digits now. Callers must pass it; "
                          "this breaks `order_total` and `refund` until they do.")
    assert _rules(found) == []


def test_non_breaking_claim_vs_a_removed_public_function(shop):
    (shop.path / "shop/__init__.py").write_text("")
    _change(shop, "shop/pricing.py", "def apply_discount(total, percent):", "def discount(total, percent):")
    report = review(shop.path, "HEAD~1..HEAD")
    found = _desc(report, "Rename the discount helper; non-breaking.")
    assert ("description-contradiction", "error") in _rules(found)


def test_docs_only_claim(shop):
    _change(shop, "shop/pricing.py", "def round_price(value):\n", 'def round_price(value):\n    """Two places."""\n')
    report = review(shop.path, "HEAD~1..HEAD")
    assert _rules(_desc(report, "Docs only: a docstring for round_price.")) == []
    _change(shop, "shop/pricing.py", "round(value, 2)", "round(value, 3)")
    report = review(shop.path, "HEAD~1..HEAD")
    for words in ('The other claims, such as "documentation only", are checked as before.', "Documentation only.", "docs: pricing"):
        assert not any(f.rule == "description-contradiction" for f in _desc(report, words))


def test_does_not_change_claim(shop):
    report = _break_round_price(shop)
    found = _desc(report, "`round_price` takes digits. This does not change `round_price` callers... or `Cart`.")
    assert not [f for f in found if f.rule == "description-contradiction" and "`Cart`" in f.title]
    found = _desc(report, "Adds digits. It does not change `round_price`.")
    assert [f for f in found if f.rule == "description-contradiction" and "`round_price`" in f.title]


def test_rename_and_remove_claims_that_the_diff_does_not_carry_out(shop):
    report = _break_round_price(shop)
    found = _desc(report, "Rename `round_price` to `round_money`. Remove `Cart.total`.")
    titles = [f.title for f in found if f.rule == "description-claim-unmet"]
    assert any("`round_price` is renamed to `round_money`" in t for t in titles)
    assert any("`Cart.total` is removed" in t for t in titles)


PROMISED = {
    "Remove `legacy_total`.": ["legacy_total"],
    "This change removes `_price`.": ["_price"],
    "refactor(cart)!: drop the unused helper `legacy_total`": ["legacy_total"],
    "We also delete `Cart.total`, `Cart.tax()` and the class `Till`.": ["Cart.total", "Cart.tax", "Till"],
    "Removed `legacy_total` because nobody calls it": ["legacy_total"],
    "Removes the unused `legacy_total` helper and `_RATE` constant.": ["legacy_total", "_RATE"],
    # said of something else than the change, or of something else than the code that is named: five of these stood in our own pull requests
    "So a removed method with a common name, such as `of` or `get`, was said to be used at calls of other classes.": [],
    "When a function or method is removed, `diff-impact` looks for the places that still use it.": [],
    "`code-intel docs` deletes the pages that a former run listed in docs.json and this one does not make.": [],
    'The review reported every use there as an error: "`_price` was removed but 8 reference(s) still use `_price`".': [],
    "It asks that, with the reader that tells who still uses a removed name; `test_self_is_an_argument` holds each of them.": [],
    "Before, `price_of` failed when a file was deleted.": [],
    "Remove `legacy_total` from `__all__`.": [],  # the name goes there, and the function stays
    "Remove `legacy_total` and `Cart.tax` from `__all__`.": [],
    "Remove `legacy_total` in the examples.": [],
    "Remove `legacy_total` (docs only).": [],
    "Remove the `strict` option.": [],
    "Drop support for `legacy_total`.": [],
    "Remove the check that `legacy_total` is called.": [],
    "Delete each local after `round_price` is copied.": [],
}


@pytest.mark.parametrize("sentence", PROMISED)
def test_a_removal_is_promised_where_the_change_removes_what_is_named(sentence):
    claims = [c for c in parse(sentence, "pull request").claims if c.kind == "remove"]
    assert [name for c in claims for name in c.targets] == PROMISED[sentence]


def test_tests_claims(shop):
    report = _break_round_price(shop)
    found = _desc(report, "`round_price` takes digits. Adds tests. Covered by test_round_digits.")
    titles = [f.title for f in found if f.rule == "description-tests"]
    assert any("changes no test file" in t for t in titles)
    assert any("`test_round_digits`" in t and "not in the repository" in t for t in titles)


@pytest.mark.parametrize(
    ("named", "looked_for"),
    [
        ("`test_orders.py`", ["test_orders.py"]),
        ("`./tests/test_orders.py`", ["tests/test_orders.py"]),
        ("code_intel/tests/test_orders.py::test_total", ["code_intel/tests/test_orders.py::test_total"]),
        ("tests/test_orders.py::TestCart::test_total", ["tests/test_orders.py::TestCart::test_total"]),
        ("`orders_test.py`, pkg/orders_test.py.", ["orders_test.py", "pkg/orders_test.py"]),
        ("tests/helpers.py", ["tests/helpers.py"]),
        ("`test_total` and TestCart.test_total()", ["test_total", "test_total"]),
        ("https://example.com/shop/blob/main/tests/test_orders.py", ["tests/test_orders.py"]),
        ("https://example.com/shop/blob/main/test_orders.py", []),  # a link says itself where it leads
        ("test_orders.pyc", []),
        ("test_or*.py, `tests/*_test.py` and `test_order_*`", ["test_or*.py", "tests/*_test.py", "test_order_*"]),
        ("`pytest tests/**/test_*.py **/test_orders.py`", ["tests/**/test_*.py", "**/test_orders.py"]),
        ("**test_total**, **tests/test_orders.py** and test_go_<language>.py", ["test_total", "tests/test_orders.py"]),
    ],
)
def test_a_test_file_is_read_with_its_whole_name(named, looked_for):
    [claim] = parse(f"Tests added: {named}", "test").claims
    assert claim.targets == looked_for


BILLS = """\
from tests.base import Rounds
from shop.pricing import round_price


def test_price():
    assert round_price(1) == 1


class TestBill:
    def test_total(self):
        assert round_price(2) == 2


class TestOther(Rounds):
    pass
"""
BASE = "class Rounds:\n    def test_rounds(self):\n        assert True\n\n\ndef test_contract():\n    assert True\n"
NAMED = "from tests.base import Rounds as TestRounds, test_contract as test_it\nfrom unittest import TestCase\nfrom hypothesis.x import test_theirs\n\n\nclass TestCases(TestCase):\n    pass\n"


THERE = [
    "test_orders.py",
    "tests/test_orders.py",
    "tests/test_orders.py::test_order_total",
    "test_order_total",
    "test_or*.py",
    "tests/test_*orders.py",
    "tests/**/test_or*.py",
    "**/tests/test_orders.py",
    "test_*_total",
    "test_orde*",
    "tests/test_bills.py::TestBill::test_total",
    "tests/test_bills.py::TestBill",
    "test_bills.py::test_price",
    "tests/test_*.py::TestBill::test_total",
    "tests/test_bills.py::TestOther::test_rounds",  # its base has it, and pytest runs it under this name
    "test_total",
    "tests/test_named.py::test_it",  # pytest runs what the module has under the name, wherever it comes from
    "tests/test_named.py::TestRounds::test_rounds",
    "tests/test_star.py::Rounds::test_rounds",
    "tests/test_star.py::test_contract",
    "tests/test_named.py::test_theirs",  # a library's, which nobody has read
    "tests/test_named.py::TestCases::test_theirs",
]
NOT_THERE = [
    "test_gone.py",
    "tests/test_gone.py",
    "tests/test_orders.py::test_order_total_gone",
    "test_order_total_gone",
    "test_gone*.py",
    "tests/test_*gone.py",
    "tests/**/test_gone*.py",
    "**/tests/test_gone.py",
    "test_*_total_gone",
    "test_orde*_gone",
    "tests/test_named.py::test_contract",
    "tests/test_named.py::TestRounds::test_gone",
    "tests/test_star.py::test_gone",
    "tests/test_gone.py::test_price",
    "tests/test_orders.py::test_price",
    "tests/test_bills.py::TestOther::test_total",
    "tests/test_bills.py::TestGone::test_total",
    "tests/test_bills.py::test_total",
    "tests/test_go*.py::TestBill::test_total",
]


def test_a_test_is_looked_for_where_its_name_says(shop):
    shop.write("tests/__init__.py", "")
    shop.write("tests/test_named.py", NAMED)
    shop.write("tests/test_star.py", "from tests.base import *\n")
    shop.write("tests/base.py", BASE)
    shop.write("tests/test_bills.py", BILLS)
    shop.commit("bills")
    report = _break_round_price(shop)
    said = {
        name: [f.title for f in _desc(report, f"`round_price` takes digits. `{name}` holds it.") if f.rule == "description-tests"]
        for name in THERE + NOT_THERE
    }
    assert [(name, said[name]) for name in THERE if any("is not in the repository" in title for title in said[name])] == []
    assert {name: said[name] for name in NOT_THERE} == {
        name: [f"The description names the test `{name}`, which is not in the repository after this change"] for name in NOT_THERE
    }


def test_the_note_that_a_test_does_not_reach_the_change_is_about_that_test(shop):
    shop.write("tests/base.py", BASE)
    shop.write("tests/test_bills.py", BILLS + "\n\nclass TestFar:\n    def test_total(self):\n        assert True\n")
    shop.commit("bills")
    report = _break_round_price(shop)
    says = "`round_price` takes digits. `tests/test_bills.py::{}::test_total` holds it."
    assert not [f for f in _desc(report, says.format("TestBill")) if f.rule == "description-tests"]
    [note] = [f for f in _desc(report, says.format("TestFar")) if f.rule == "description-tests"]
    assert "does not reach the changed code" in note.title


GUARD = "    value = value or 0\n"


def _commit(shop, old: str, new: str, message: str) -> str:
    """Edit shop/pricing.py and commit it with *message*: the commit's sha."""
    import subprocess

    _change(shop, "shop/pricing.py", old, new)
    subprocess.run(["git", "commit", "-q", "--amend", "-m", message], cwd=shop.path, check=True, capture_output=True)
    return _sha(shop.path, "HEAD")


def _add_guard(shop, message: str, guard: str = GUARD) -> str:
    return _commit(shop, "    return round(value, 2)", guard + "    return round(value, 2)", message)


def _guard_reformatted(shop, reformat_message: str) -> str:
    """A guard added for a reason (#12), then its line reformatted in a commit of its own: that commit's sha."""
    _add_guard(shop, "Fix crash on None prices (#12)", guard="    value = value  or 0\n")
    return _commit(shop, "    value = value  or 0\n", GUARD, reformat_message)


def _review_removing_the_guard(shop):
    _change(shop, "shop/pricing.py", GUARD, "")
    # the graph checks only: undoes-recent-fix would take over a recent fix (test_qa_history checks that hand-over)
    return review(shop.path, "HEAD~1..HEAD", checks=ALL_CHECKS)


def _why_findings(report, shop, description: str = "Simplify `round_price`."):
    return [f for f in _desc(report, description, repo=shop.path) if f.rule == "description-why"]


def test_why_of_removed_lines_comes_from_the_commit_that_added_them(shop):
    _add_guard(shop, "Fix crash on None prices (#12)")
    report = _review_removing_the_guard(shop)
    [f] = _why_findings(report, shop)
    assert "#12" in f.title and "Fix crash on None prices" in f.title and f.side == "LEFT"
    assert not _why_findings(report, shop, "Simplify `round_price`; #12 is fixed upstream.")


def test_why_names_a_commit_whose_body_alone_gives_a_reason(shop):
    # No "fix", no issue number: the why layer's reader finds the sentence that states it.
    _add_guard(shop, "Default missing prices\n\nFree items arrive with no price, so the value must default to 0 to "
                     "avoid a TypeError in round().")
    [f] = _why_findings(_review_removing_the_guard(shop), shop)
    assert "Default missing prices" in f.title


def test_why_ignores_lines_a_formatter_added(shop):
    # A reformat moved the lines; it says nothing about why they exist, so it is not cited as their reason.
    _add_guard(shop, "style: run black (fix #7)")
    assert not _why_findings(_review_removing_the_guard(shop), shop)


def test_why_looks_past_a_formatter_to_the_commit_that_wrote_the_line(shop):
    # Plain blame stops at the formatter, which says nothing; blame past it reaches the reason, and the evidence
    # names the commit it looked past, so the claim can be checked.
    black = _guard_reformatted(shop, "style: run black")
    [f] = _why_findings(_review_removing_the_guard(shop), shop)
    assert "#12" in f.title and "Fix crash on None prices" in f.title
    assert f.evidence[0].fact == f"git blame: {f.facts['commit'][:8]}, past formatting {black[:8]}"
    assert f.facts["past_formatting"] == [black]


def test_plain_blame_names_the_formatter(shop):
    black = _guard_reformatted(shop, "style: run black")
    line = (shop.path / "shop/pricing.py").read_text().splitlines().index(GUARD.rstrip("\n")) + 1
    [r] = why_of_lines(Ancestry(shop.path, "HEAD"), "shop/pricing.py", [line], look_past_formatting=False)
    assert r.sha == black and r.mechanical and not r.gives_a_reason


def test_why_skips_the_commits_in_git_blame_ignore_revs_and_survives_unknown_ones(shop):
    # "Tidy pricing" does not say it only reformats: only the project's list does. A listed sha this clone lacks
    # must not break blame.
    tidy = _guard_reformatted(shop, "Tidy pricing")
    (shop.path / ".git-blame-ignore-revs").write_text(f"# formatter passes\n{tidy}\n{'0' * 39}1  # not in this clone\n")
    shop.commit("list the formatter pass")
    [f] = _why_findings(_review_removing_the_guard(shop), shop)
    assert "#12" in f.title


# ── through the commands ─────────────────────────────────────────────────────


def test_review_command_checks_a_description_file(shop, tmp_path):
    from click.testing import CliRunner

    from code_intel.cli import cli

    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    desc = tmp_path / "pr.md"
    desc.write_text("refactor: no behaviour change")
    res = CliRunner().invoke(cli, ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--format", "json",
                                   "--description", str(desc)])
    assert res.exit_code == 0, res.output
    assert any(f["rule"] == "description-contradiction" for f in json.loads(res.output)["findings"])


def test_prepush_checks_the_commit_messages_and_pr_checks_the_event(cart_pr, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from code_intel.cli import cli

    root, db = cart_pr  # the commit message is "feature: totals per currency"; cart_total got a required parameter
    data = json.loads(CliRunner().invoke(cli, ["prepush", "--db", str(db), "--repo", str(root), "--committed",
                                               "--json"], catch_exceptions=False).stdout)
    assert data["description"]["source"] == "commit messages"
    desc = tmp_path / "pr.md"
    desc.write_text("Refactor: no behaviour change.")
    data = json.loads(CliRunner().invoke(cli, ["prepush", "--db", str(db), "--repo", str(root), "--committed",
                                               "--description", str(desc), "--json"], catch_exceptions=False).output)
    assert any(f["rule"] == "description-contradiction" and f["severity"] == "error" for f in data["findings"])

    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {
        "number": 3, "title": "Totals per currency", "body": "Pure refactor, nothing breaks.",
        "base": {"sha": _sha(root, "main"), "ref": "main"}, "head": {"sha": _sha(root, "feature"), "ref": "feature"}},
        "repository": {"full_name": "octo/shop"}}))
    res = CliRunner().invoke(cli, ["pr", "--event", str(event), "--db", str(db), "--repo", str(root), "--json"],
                             catch_exceptions=False)
    data = json.loads(res.output)
    assert data["description"]["source"] == "pull request"
    assert any(f["rule"] == "description-contradiction" for f in data["findings"])


def _sha(root, ref):
    import subprocess

    return subprocess.run(["git", "rev-parse", ref], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


def test_describe_bench_runs_end_to_end_on_a_small_repo(shop, tmp_path):
    from eval.review.describe_bench import main

    out = tmp_path / "d.json"
    assert main(["--repo", str(shop.path), "--per-kind", "1", "--clean", "0", "--out", str(out)]) == 0
    data = json.loads(out.read_text())
    seeded = data["summary"]["seeded"]
    assert seeded["lie"]["n"] >= 2  # at least the signature and delete edits exist in the shop repo
    assert seeded["lie"]["all"] == seeded["lie"]["n"]  # every lie is caught here
    assert seeded["honest"]["all"] == seeded["honest"]["n"]  # and no honest description is flagged


@pytest.mark.parametrize("option", [("review", "--description"), ("review", "--verify"), ("prepush", "--description")])
@pytest.mark.parametrize("name", ["no-such-file.md", "a-folder"])
def test_a_file_that_cannot_be_read_is_named_before_any_work(tmp_path, monkeypatch, option, name):
    from click.testing import CliRunner

    from code_intel.cli import cli

    (tmp_path / "a-folder").mkdir()
    monkeypatch.chdir(tmp_path)  # no repository: whatever starts to work fails in another way
    res = CliRunner().invoke(cli, [*option, name])
    assert (res.exit_code, type(res.exception)) == (2, SystemExit), res.output
    assert name in res.output and option[1] in res.output


def test_a_description_and_findings_come_from_stdin_too(shop):
    from click.testing import CliRunner

    from code_intel.cli import cli

    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    ask = ["review", "--no-model", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--format", "json"]
    told = CliRunner().invoke(cli, [*ask, "--description", "-"], input="refactor: no behaviour change")
    assert told.exit_code == 0, told.output
    assert any(f["rule"] == "description-contradiction" for f in json.loads(told.output)["findings"])
    checked = CliRunner().invoke(cli, [*ask, "--verify", "-"], input="[]")
    assert checked.exit_code == 0, checked.output


def test_tests_only_scope_is_never_a_model_free_claim(shop):
    _change(shop, "shop/pricing.py", "round(value, 2)", "round(value, 3)")
    report = review(shop.path, "HEAD~1..HEAD")
    for text in ("This patch only changes tests.", "test: more cases", "Expose prices for tests only."):
        assert not any(f.rule == "description-contradiction" for f in _desc(report, text))
        assert "tests-only" not in {c.kind for c in parse(text, "pr").claims}


@pytest.mark.parametrize(("claim", "rule"), [
    ("Non-breaking", "description-contradiction"),
    ("Does not change `round_price`", "description-contradiction"),
    ("Rename `round_price` to `round_money`", "description-claim-unmet"),
])
def test_quoted_example_is_not_the_authors_claim(shop, claim, rule):
    report = _break_round_price(shop)
    assert any(f.rule == rule for f in _desc(report, claim))
    example = f'The guide uses "Example. {claim}." for another patch.'
    assert not any(f.rule == rule for f in _desc(report, example))


def test_quotation_preserves_the_authors_own_words(shop):
    report = _break_round_price(shop)
    sentence = "The guide’s ‘no behaviour change’ example doesn't change `round_price`."
    [finding] = [f for f in _desc(report, sentence) if f.rule == "description-contradiction"]
    assert "`round_price`" in finding.title and sentence in finding.evidence[0].note
    assert not parse('No "public" API changes.', "pr").claims
    assert not parse("The example 'Remove `round_price`' is about a different change.", "pr").claims


def test_unclosed_quotations_leave_later_claims_readable():
    found = []
    start = time.process_time()
    for unit in (" ‘a", " 'a", " “a", ' \\"'):
        text = unit * 10000 + ' "Rename old to new." Non-breaking.'
        found.append([c.kind for c in parse(text, "pr").claims])
    assert time.process_time() - start < 1
    assert found == [["non-breaking"]] * 4


@pytest.mark.parametrize("marks", ['""', "''", "“”", "‘’"])
def test_quoted_name_in_an_unquoted_claim(marks):
    left, right = marks
    for name, target in (("parse_orders", "parse_orders"), ("f()", "f")):
        sentence = f"This does not change {left}{name}{right}."
        [claim] = parse(sentence, "pr").claims
        assert (claim.kind, claim.targets, claim.sentence) == ("does-not-change", [target], sentence)


@pytest.mark.parametrize("marks", ['""', "''", "“”", "‘’"])
def test_quoted_name_in_a_test_command(marks):
    left, right = marks
    [claim] = parse(f"pytest tests/test_x.py -k {left}test_min_max{right}", "pr").claims
    assert (claim.kind, claim.targets) == ("tests", ["tests/test_x.py", "test_min_max"])


@pytest.mark.parametrize("marks", ['""', "''", "“”", "‘’"])
def test_quoted_name_exception_does_not_expose_claims(marks):
    left, right = marks
    for text in ("no behaviour change", "non-breaking", "nonBreaking", "docs only", "This does not change parse_orders."):
        assert not parse(f"The warning {left}{text}{right} is gone.", "pr").claims
