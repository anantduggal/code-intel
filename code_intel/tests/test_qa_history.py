"""``undoes-recent-fix``: a change that rewrites lines a recent code fix wrote."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.qa.history import RULE, check_undoes_recent_fix
from code_intel.review.checks import ALL_CHECKS
from code_intel.review.describe import Ancestry, check_description, parse, why_of_lines
from code_intel.review.engine import review, review_snapshots
from code_intel.review.linemap import diff_texts
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests import test_review_checks as base
from code_intel.tests.test_review_checks import _change
from code_intel.tests.test_review_describe import GUARD, _add_guard, _commit, _guard_reformatted

CHECKS = (*ALL_CHECKS, check_undoes_recent_fix)
LONG_AGO = "2001-01-01T00:00:00+0000"


@pytest.fixture
def shop(git_repo):
    """The review checks' shop repository (shop/pricing.py and its callers), at one commit."""
    repo = git_repo("shop")
    for path, text in (
        ("pyproject.toml", base.PYPROJECT),
        ("shop/__init__.py", base.INIT),
        ("shop/pricing.py", base.PRICING),
        ("shop/orders.py", base.ORDERS),
        ("tests/test_orders.py", base.TESTS),
    ):
        repo.write(path, text)
    repo.commit("shop")
    return repo


def _undone(shop, **kw):
    report = review(shop.path, "HEAD~1..HEAD", checks=CHECKS)
    found = [f for f in report.findings if f.rule == RULE]
    return check_undoes_recent_fix(report.context, **kw) if kw else found


def _remove_guard(shop) -> None:
    _change(shop, "shop/pricing.py", GUARD, "")


def test_removing_a_line_a_recent_fix_added_is_flagged_on_the_head_side(shop):
    fix = _add_guard(shop, "Fix crash on None prices (#12)")
    _remove_guard(shop)
    [f] = _undone(shop)
    assert (f.severity, f.path, f.side) == ("warning", "shop/pricing.py", "RIGHT")
    assert f.facts["commit"] == fix and f.facts["refs"] == ["12"] and f.facts["age_days"] == 0
    assert "Fix crash on None prices" in f.title and "(#12)" in f.title
    assert [(e.side, e.snippet) for e in f.evidence] == [("LEFT", GUARD.strip())]
    # a pure deletion: the comment sits on the head line next to the gap, inside round_price
    head = (shop.path / "shop/pricing.py").read_text().splitlines()
    assert f.line is not None and head[f.line - 1].startswith("def round_price")


def test_rewriting_the_fixed_line_anchors_on_the_new_line(shop):
    _add_guard(shop, "Fix crash on None prices")
    _change(shop, "shop/pricing.py", GUARD, "    value = value if value is not None else 1\n")
    [f] = _undone(shop)
    head = (shop.path / "shop/pricing.py").read_text().splitlines()
    assert f.line is not None and head[f.line - 1] == "    value = value if value is not None else 1"


def test_lines_from_a_fix_to_docs_typing_or_lint_or_from_a_reason_that_is_not_a_fix_are_quiet(shop):
    for message in ("Fix typo in round_price docs", "fix mypy typing errors", "Default missing prices to 0"):
        _add_guard(shop, message)
        _remove_guard(shop)
        assert not _undone(shop), message


def test_a_fix_older_than_the_window_is_quiet(shop, monkeypatch):
    monkeypatch.setenv("GIT_COMMITTER_DATE", LONG_AGO)
    _add_guard(shop, "Fix crash on None prices")
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    _remove_guard(shop)
    assert not _undone(shop)
    [f] = _undone(shop, window_days=100 * 365)
    assert f.facts["age_days"] > 365


def test_blame_looks_past_a_reformat_to_the_fix(shop):
    black = _guard_reformatted(shop, "style: run black")
    _remove_guard(shop)
    [f] = _undone(shop)
    assert "Fix crash on None prices" in f.title and f.facts["past_formatting"] == [black]


def test_the_fix_tests_are_named(shop):
    (shop.path / "tests/test_orders.py").write_text(
        (shop.path / "tests/test_orders.py").read_text() + "\n\ndef test_none_price():\n    assert True\n"
    )
    _add_guard(shop, "Fix crash on None prices")
    _remove_guard(shop)
    [f] = _undone(shop)
    assert f.facts["fix_tests"] == ["tests/test_orders.py"] and "tests/test_orders.py" in f.message


def test_one_finding_per_fix_commit(shop):
    _commit(
        shop,
        "    return round(value, 2)",
        GUARD + GUARD.replace("value or 0", "value + 0") + "    return round(value, 2)",
        "Fix crash on None prices",
    )
    _change(shop, "shop/pricing.py", GUARD + GUARD.replace("value or 0", "value + 0"), "")
    assert len(_undone(shop)) == 1


def test_a_head_that_is_a_folder_not_a_commit_is_dated_now(shop):
    # benchmarks review a mutated copy of a tree (SnapshotBuilder.from_dir): its label is not a commit git can show

    _add_guard(shop, "Fix crash on None prices")
    with SnapshotBuilder(shop.path) as sb:
        base = sb.at("HEAD")
        before = "\n".join(base.lines("shop/pricing.py")) + "\n"
        after = before.replace(GUARD, "")
        root = sb.scratch() / "mutated"
        shutil.copytree(base.root, root)
        (root / "shop/pricing.py").write_text(after)
        head = sb.from_dir(root, base.files, label="seeded-1")
        report = review_snapshots(base, head, diff_texts({"shop/pricing.py": (before, after)}))
    [f] = [f for f in report.findings if f.rule == RULE]
    assert f.facts["age_days"] == 0


def test_description_why_leaves_a_fix_it_reports_to_this_rule(shop):
    _add_guard(shop, "Fix crash on None prices (#12)")
    _remove_guard(shop)
    report = review(shop.path, "HEAD~1..HEAD")
    described = check_description(report, parse("Simplify `round_price`.", "test"), repo=shop.path)
    assert [f.rule for f in report.findings if f.rule == RULE] == [RULE]
    assert not [f for f in described if f.rule == "description-why"]


def test_a_change_that_only_reformats_is_quiet(shop):
    _add_guard(shop, "Fix crash on None prices")
    _change(shop, "shop/pricing.py", GUARD, GUARD.replace("value or 0", "value or 0  # noqa"))
    shop.git("commit", "-q", "--amend", "-m", "apply pyupgrade")
    assert not _undone(shop)


def _shallow(shop, depth: int) -> Path:
    """A clone that holds only the last *depth* commits, as a CI job's often does."""
    to = shop.path.parent / f"depth-{depth}"
    subprocess.run(["git", "clone", "-q", "--depth", str(depth), shop.path.as_uri(), str(to)], check=True, capture_output=True)
    return to


def _said(repo: Path) -> tuple[list[str], list[str]]:
    report = review(repo, "HEAD~1..HEAD")
    return [f.facts["commit"] for f in report.findings if f.rule == RULE], [n for n in report.notes if "shallow clone" in n]


def test_a_shallow_clone_blames_no_fix_for_the_lines_from_before_its_history(shop):
    _add_guard(shop, "Default missing prices to 0")
    shop.write("shop/mail.py", "def send(to):\n    return to.strip()\n")
    shop.commit("Fix crash on an address with a space")
    _remove_guard(shop)
    assert _said(shop.path) == ([], [])
    found, notes = _said(cut := _shallow(shop, 2))
    assert found == [] and len(notes) == 1 and "and 1 of the removed or rewritten lines may be older" in notes[0]
    for form in ("text", "markdown", "json"):
        res = CliRunner().invoke(cli, ["review", "--repo", str(cut), "HEAD~1..HEAD", "--no-model", "--format", form])
        assert res.exit_code == 0 and res.output.count("a shallow clone") == 1, res.output
    assert not [f for f in json.loads(res.output)["findings"] if f["rule"] == RULE]


def test_a_worktree_of_a_shallow_clone_counts_every_line_that_may_be_older(shop):
    """Also with the setting that makes git blame hide where the history was cut."""
    _add_guard(shop, "Default missing prices to 0")
    shop.write("shop/mail.py", "def send(to):\n    return to.strip()\n")
    shop.commit("Fix crash on an address with a space")
    text = (shop.path / "shop/pricing.py").read_text()
    shop.write("shop/pricing.py", text.replace(GUARD, "").replace("(100 - percent) / 100", "(1 - percent)"))
    shop.commit("Take the percentage as a share")
    cut = _shallow(shop, 2)
    for args in (["config", "blame.showRoot", "true"], ["worktree", "add", "-q", "../beside", "HEAD"]):
        subprocess.run(["git", "-C", str(cut), *args], check=True, capture_output=True)
    found, [note] = _said(cut.parent / "beside")
    assert found == [] and "and 2 of the removed or rewritten lines may be older" in note


def test_a_shallow_clone_still_finds_a_fix_that_its_history_holds(shop):
    fix = _add_guard(shop, "Fix crash on None prices (#12)")
    _remove_guard(shop)
    assert _said(_shallow(shop, 3)) == ([fix], [])
    assert _said(_shallow(shop, 2))[0] == []  # the fix is where the history starts: it may be older


def test_the_first_commit_of_a_whole_history_can_be_the_fix(git_repo):
    repo = git_repo("young")
    repo.write("shop/pricing.py", base.PRICING)
    fix = repo.commit("Fix crash on None prices")
    line = next(ln for ln in base.PRICING.splitlines(keepends=True) if ln.startswith("    return "))
    _change(repo, "shop/pricing.py", line, "    return 0\n")
    assert _said(repo.path) == ([fix], [])


def test_a_clone_as_deep_as_the_history_is_not_cut(git_repo):
    """git lists the first commit as the place of the cut then, though nothing is missing before it."""
    repo = git_repo("young")
    repo.write("shop/pricing.py", base.PRICING)
    fix = repo.commit("Fix crash on None prices")
    line = next(ln for ln in base.PRICING.splitlines(keepends=True) if ln.startswith("    return "))
    _change(repo, "shop/pricing.py", line, "    return 0\n")
    assert _said(_shallow(repo, 2)) == ([fix], [])


def test_a_line_that_was_formatted_after_the_cut_has_no_known_author_either(shop):
    _add_guard(shop, "Default missing prices to 0")
    shop.write("shop/mail.py", "def send(to):\n    return to.strip()\n")
    shop.commit("Fix crash on an address with a space")
    text = (shop.path / "shop/pricing.py").read_text()
    spaced = GUARD.replace(" or ", "  or  ")
    shop.write("shop/pricing.py", text.replace(GUARD, spaced))
    formatted = shop.commit("style: run black")
    shop.write("shop/pricing.py", text.replace(GUARD, ""))
    shop.commit("Drop the guard")
    cut = _shallow(shop, 3)
    found, notes = _said(cut)
    assert found == [] and len(notes) == 1
    line = 1 + text.replace(GUARD, spaced).splitlines(keepends=True).index(spaced)
    assert [r.sha for r in why_of_lines(Ancestry(shop.path, formatted), "shop/pricing.py", [line])] != [formatted]
    assert why_of_lines(Ancestry(cut, formatted), "shop/pricing.py", [line]) == []


def test_a_change_that_only_reformats_is_not_called_unchecked(shop):
    _add_guard(shop, "Default missing prices to 0")
    shop.write("shop/mail.py", "def send(to):\n    return to.strip()\n")
    shop.commit("Fix crash on an address with a space")
    text = (shop.path / "shop/pricing.py").read_text()
    shop.write("shop/pricing.py", text.replace(GUARD, ""))
    shop.commit("Run black on everything")
    assert _said(_shallow(shop, 2)) == ([], [])
