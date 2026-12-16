"""Description vs diff: the claims of a pull request's description, checked against the diff and both graphs."""

from __future__ import annotations

import json

import pytest

from code_intel.review.describe import check_description, parse, sentences
from code_intel.review.engine import review
from code_intel.tests import test_review_checks as base
from code_intel.tests.test_review_checks import _change


@pytest.fixture
def shop(git_repo):
    return base.shop.__wrapped__(git_repo)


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
    [f] = [f for f in _desc(report, "Documentation only.") if f.rule == "description-contradiction"]
    assert f.path == "shop/pricing.py"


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


def test_tests_claims(shop):
    report = _break_round_price(shop)
    found = _desc(report, "`round_price` takes digits. Adds tests. Covered by test_round_digits.")
    titles = [f.title for f in found if f.rule == "description-tests"]
    assert any("changes no test file" in t for t in titles)
    assert any("`test_round_digits`" in t and "not in the repository" in t for t in titles)


def test_why_of_removed_lines_comes_from_the_commit_that_added_them(shop):
    _change(shop, "shop/pricing.py", "    return round(value, 2)", "    value = value or 0\n    return round(value, 2)")
    import subprocess

    subprocess.run(["git", "commit", "-q", "--amend", "-m", "Fix crash on None prices (#12)"], cwd=shop.path,
                   check=True, capture_output=True)
    _change(shop, "shop/pricing.py", "    value = value or 0\n", "")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = [f for f in _desc(report, "Simplify `round_price`.", repo=shop.path) if f.rule == "description-why"]
    assert "#12" in f.title and "Fix crash on None prices" in f.title and f.side == "LEFT"
    assert not [f for f in _desc(report, "Simplify `round_price`; #12 is fixed upstream.", repo=shop.path)
                if f.rule == "description-why"]


def _commit_line_then_remove_it(shop, message: str):
    import subprocess

    _change(shop, "shop/pricing.py", "    return round(value, 2)", "    value = value or 0\n    return round(value, 2)")
    subprocess.run(["git", "commit", "-q", "--amend", "-m", message], cwd=shop.path, check=True, capture_output=True)
    _change(shop, "shop/pricing.py", "    value = value or 0\n", "")
    return review(shop.path, "HEAD~1..HEAD")


def test_why_quotes_the_reason_the_commit_message_states(shop):
    # No "fix", no issue number: only the body says why. The why layer's reader finds that sentence.
    report = _commit_line_then_remove_it(
        shop, "Default missing prices\n\nFree items arrive with no price, so the value must default to 0 to avoid a "
              "TypeError in round().")
    [f] = [f for f in _desc(report, "Simplify `round_price`.", repo=shop.path) if f.rule == "description-why"]
    assert "must default to 0 to avoid a TypeError" in f.message


def test_why_ignores_lines_a_formatter_added(shop):
    # A reformat moved the lines; it says nothing about why they exist, so it is not cited as their reason.
    report = _commit_line_then_remove_it(shop, "style: run black (fix #7)")
    assert not [f for f in _desc(report, "Simplify `round_price`.", repo=shop.path) if f.rule == "description-why"]


def test_why_looks_past_a_formatter_to_the_commit_that_wrote_the_line(shop):
    # The guard is written for a reason, then a formatter rewrites its line. Plain blame stops at the formatter,
    # which says nothing; blame past it reaches the reason, and the evidence names the commit it looked past.
    import subprocess

    _change(shop, "shop/pricing.py", "    return round(value, 2)", "    value = value  or 0\n    return round(value, 2)")
    subprocess.run(["git", "commit", "-q", "--amend", "-m", "Fix crash on None prices (#12)"], cwd=shop.path,
                   check=True, capture_output=True)
    _change(shop, "shop/pricing.py", "    value = value  or 0\n", "    value = value or 0\n")
    subprocess.run(["git", "commit", "-q", "--amend", "-m", "style: run black"], cwd=shop.path, check=True,
                   capture_output=True)
    black = _sha(shop.path, "HEAD")
    _change(shop, "shop/pricing.py", "    value = value or 0\n", "")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = [f for f in _desc(report, "Simplify `round_price`.", repo=shop.path) if f.rule == "description-why"]
    assert "#12" in f.title and "Fix crash on None prices" in f.title
    assert f.evidence[0].fact == f"git blame: {f.facts['commit'][:8]}, past formatting {black[:8]}"
    assert f.facts["past_formatting"] == [black]


def test_why_skips_the_commits_in_git_blame_ignore_revs_and_survives_unknown_ones(shop):
    # A project lists its formatter passes in .git-blame-ignore-revs; a sha this clone lacks must not break blame.
    import subprocess

    _change(shop, "shop/pricing.py", "    return round(value, 2)", "    value = value  or 0\n    return round(value, 2)")
    subprocess.run(["git", "commit", "-q", "--amend", "-m", "Fix crash on None prices (#12)"], cwd=shop.path,
                   check=True, capture_output=True)
    _change(shop, "shop/pricing.py", "    value = value  or 0\n", "    value = value or 0\n")
    subprocess.run(["git", "commit", "-q", "--amend", "-m", "Tidy pricing"], cwd=shop.path, check=True,
                   capture_output=True)  # a reformat whose subject does not say so: only the file knows
    tidy = _sha(shop.path, "HEAD")
    (shop.path / ".git-blame-ignore-revs").write_text(f"# formatter passes\n{tidy}\n{'0' * 39}1  # not in this clone\n")
    shop.commit("list the formatter pass")
    _change(shop, "shop/pricing.py", "    value = value or 0\n", "")
    report = review(shop.path, "HEAD~1..HEAD")
    [f] = [f for f in _desc(report, "Simplify `round_price`.", repo=shop.path) if f.rule == "description-why"]
    assert "#12" in f.title


# ── through the commands ─────────────────────────────────────────────────────


def test_review_command_checks_a_description_file(shop, tmp_path):
    from click.testing import CliRunner

    from code_intel.cli import cli

    _change(shop, "shop/pricing.py", "def round_price(value):", "def round_price(value, digits):")
    desc = tmp_path / "pr.md"
    desc.write_text("refactor: no behaviour change")
    res = CliRunner().invoke(cli, ["review", "HEAD~1..HEAD", "--repo", str(shop.path), "--no-cache", "--format", "json",
                                   "--description", str(desc)])
    assert res.exit_code == 0, res.output
    assert any(f["rule"] == "description-contradiction" for f in json.loads(res.output)["findings"])


def test_prepush_checks_the_commit_messages_and_pr_checks_the_event(cart_pr, tmp_path, monkeypatch):
    from click.testing import CliRunner

    from code_intel.cli import cli

    root, db = cart_pr  # the commit message is "feature: totals per currency"; cart_total got a required parameter
    data = json.loads(CliRunner().invoke(cli, ["prepush", "--db", str(db), "--repo", str(root), "--committed",
                                               "--json"], catch_exceptions=False).output)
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
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    res = CliRunner().invoke(cli, ["pr", "--event", str(event), "--db", str(db), "--repo", str(root), "--json"],
                             catch_exceptions=False)
    data = json.loads(res.output)
    assert data["description"]["source"] == "pull request"
    assert any(f["rule"] == "description-contradiction" for f in data["findings"])


def _sha(root, ref):
    import subprocess

    return subprocess.run(["git", "rev-parse", ref], cwd=root, capture_output=True, text=True, check=True).stdout.strip()


@pytest.fixture(scope="module")
def cart_pr(tmp_path_factory):
    return base.cart_pr.__wrapped__(tmp_path_factory)


def test_describe_bench_runs_end_to_end_on_a_small_repo(shop, tmp_path):
    from eval.review.describe_bench import main

    out = tmp_path / "d.json"
    assert main(["--repo", str(shop.path), "--per-kind", "1", "--clean", "0", "--out", str(out)]) == 0
    data = json.loads(out.read_text())
    seeded = data["summary"]["seeded"]
    assert seeded["lie"]["n"] >= 2  # at least the signature and delete edits exist in the shop repo
    assert seeded["lie"]["all"] == seeded["lie"]["n"]  # every lie is caught here
    assert seeded["honest"]["all"] == seeded["honest"]["n"]  # and no honest description is flagged
