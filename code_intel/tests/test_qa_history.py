"""``undoes-recent-fix``: a change that rewrites lines a recent code fix wrote."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import GraphStore
from code_intel.qa.history import RULE, check_undoes_recent_fix
from code_intel.review.checks import ALL_CHECKS
from code_intel.review.describe import Ancestry, check_description, parse, why_of_lines
from code_intel.review.engine import review, review_snapshots
from code_intel.review.linemap import diff_texts
from code_intel.review.model import Report
from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests import test_review_checks as base
from code_intel.tests.conftest import GitRepo
from code_intel.tests.test_review_checks import _change
from code_intel.tests.test_review_describe import GUARD, _add_guard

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


def _function(name: str, guard: str = "") -> str:
    text = f"def {name}(value):\n{guard}    return round(value, 2)\n"
    return text + "\n\n" + text.replace(name, "again") if name == "twice" else text


# What each file's guard came from: its message, and the guard. One later commit takes all of them away.
FIXES = {
    "removed": ("Fix crash on None prices (#12)", GUARD),
    "rewritten": ("Fix crash on None rates", GUARD),
    "twice": ("Fix crash on None sums", GUARD),  # in two functions
    "formatted": ("Fix crash on None taxes", GUARD.replace(" or ", "  or ")),
    "old": ("Fix crash on None fees", GUARD),
    "docs": ("Fix typo in the docs of round", GUARD),
    "typing": ("fix mypy typing errors", GUARD),
    "no_fix": ("Default missing prices to 0", GUARD),
}
ANOTHER_WAY = "    value = value if value is not None else 1\n"


@pytest.fixture(scope="module")
def undone(tmp_path_factory) -> tuple[Path, dict[str, str], Report]:
    """(repository, the commit of each guard, the review of the change that undoes all of them)"""
    repo = GitRepo(tmp_path_factory.mktemp("shop"))
    repo.write("pyproject.toml", base.PYPROJECT)
    repo.write("shop/__init__.py", "")
    for name in FIXES:
        repo.write(f"shop/{name}.py", _function(name))
    repo.commit("shop")
    commits = {}
    for name, (message, guard) in FIXES.items():
        repo.write(f"shop/{name}.py", _function(name, guard))
        if name == "removed":
            repo.write("tests/test_removed.py", "def test_none_price():\n    assert True\n")
        with pytest.MonkeyPatch.context() as patch:
            if name == "old":
                patch.setenv("GIT_COMMITTER_DATE", LONG_AGO)
            commits[name] = repo.commit(message)
    repo.write("shop/formatted.py", _function("formatted", GUARD))
    commits["black"] = repo.commit("style: run black")
    for name in FIXES:
        repo.write(f"shop/{name}.py", _function(name, ANOTHER_WAY if name == "rewritten" else ""))
    repo.commit("Simplify the prices")
    return repo.path, commits, review(repo.path, "HEAD~1..HEAD", checks=CHECKS)


def test_a_change_that_undoes_recent_fixes_names_each_of_them_once(undone):
    _, commits, report = undone
    found = {Path(f.path).stem: f for f in report.findings if f.rule == RULE}
    assert len([f for f in report.findings if f.rule == RULE]) == len(found)  # also where a fix wrote in two functions
    assert {name: f.facts["commit"] for name, f in found.items()} == {
        name: commits[name] for name in ("removed", "rewritten", "twice", "formatted")
    }  # none that is over a year old, and none of a commit that fixes no code
    f = found["removed"]
    assert (f.severity, f.path, f.side) == ("warning", "shop/removed.py", "RIGHT")
    assert f.facts["refs"] == ["12"] and f.facts["age_days"] == 0
    assert "Fix crash on None prices" in f.title and "(#12)" in f.title
    assert [(e.side, e.snippet) for e in f.evidence] == [("LEFT", GUARD.strip())]
    assert f.facts["fix_tests"] == ["tests/test_removed.py"] and "tests/test_removed.py" in f.message
    assert found["formatted"].facts["past_formatting"] == [commits["black"]]  # blame looks past it


def test_the_comment_stands_on_the_new_line_or_beside_the_gap(undone):
    repo, _, report = undone
    at = {Path(f.path).stem: (repo / f.path).read_text().splitlines()[(f.line or 0) - 1] for f in report.findings if f.rule == RULE}
    assert at["removed"].startswith("def removed") and at["rewritten"] == ANOTHER_WAY.rstrip()


def test_a_fix_counts_as_long_as_the_window_says(undone):
    _, commits, report = undone
    found = {f.facts["commit"]: f for f in check_undoes_recent_fix(report.context, window_days=100 * 365)}
    assert found[commits["old"]].facts["age_days"] > 365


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


def _remove_guard(shop) -> None:
    _change(shop, "shop/pricing.py", GUARD, "")


def test_description_why_leaves_a_fix_it_reports_to_this_rule(shop):
    _add_guard(shop, "Fix crash on None prices (#12)")
    _remove_guard(shop)
    report = review(shop.path, "HEAD~1..HEAD")
    described = check_description(report, parse("Simplify `round_price`.", "test"), repo=shop.path)
    assert [f.rule for f in report.findings if f.rule == RULE] == [RULE]
    assert not [f for f in described if f.rule == "description-why"]


# What wrote the guard in each file: the subject, how many other files that commit touched, and the rule that names it. The
# first sentence of each message that gives a reason, and the issue in it, are about something else.
WROTE = {
    "alone": ("Default missing prices to 0", 0, "description-why"),
    "wide": ("docs: a site built from the code, a README as its landing page, and the numbers of the scripts (#7)", 21, "description-why"),
    "fix": ("Fix crash on None rates", 20, RULE),
}
ELSEWHERE = "The long pages moved to the site because no run had produced their examples, as #143241 of another project asks."


def test_a_comment_on_removed_lines_names_their_commit_and_quotes_nothing_else_of_its_message(git_repo, tmp_path):
    """Nothing in a message says which lines a sentence is about, so no sentence of it is held against the change."""
    repo = git_repo("wrote")
    repo.write("pyproject.toml", base.PYPROJECT)
    for name in WROTE:
        repo.write(f"shop/{name}.py", _function(name))
    repo.commit("shop")
    commits = {}
    for name, (subject, others, _) in WROTE.items():
        repo.write(f"shop/{name}.py", _function(name, GUARD))
        for n in range(others):
            repo.write(f"docs/{name}/{n}.md", f"page {n}\n")
        commits[name] = repo.commit(f"{subject}\n\n{ELSEWHERE}")
    for name in WROTE:
        repo.write(f"shop/{name}.py", _function(name))
    repo.commit("Take prices as they come: the caller checks them now")
    GraphStore(tmp_path / "graph.db").init_db()
    args = ["pr", "--base", "HEAD~1", "--head", "HEAD", "--db", str(tmp_path / "graph.db"), "--repo", str(repo.path), "--json"]
    said = CliRunner().invoke(cli, args, catch_exceptions=False).stdout
    found = {Path(f["path"]).stem: f for f in json.loads(said)["findings"] if f["rule"] in ("description-why", RULE)}
    assert {name: (f["facts"]["commit"], f["rule"]) for name, f in found.items()} == {
        name: (commits[name], rule) for name, (_, _, rule) in WROTE.items()
    }
    assert [(found[name]["message"], found[name]["suggestion"]) for name in ("alone", "wide")] == [("", "")] * 2
    assert "because no run" not in said and "#143241" not in said
    assert all(f'{commits[name][:8]} "{WROTE[name][0]}"' in f["title"] for name, f in found.items())


def _shallow(shop, depth: int) -> Path:
    """A clone that holds only the last *depth* commits, as a CI job's often does."""
    to = shop.path.parent / f"depth-{depth}"
    subprocess.run(["git", "clone", "-q", "--depth", str(depth), shop.path.as_uri(), str(to)], check=True, capture_output=True)
    return to


def _said(repo: Path) -> tuple[list[str], list[str]]:
    report = review(repo, "HEAD~1..HEAD")
    return [f.facts["commit"] for f in report.findings if f.rule == RULE], [n for n in report.notes if "shallow clone" in n]


def test_a_shallow_clone_blames_no_fix_and_counts_every_line_that_may_be_older(shop):
    """Also in a worktree of it, and with the setting that makes git blame hide where the history was cut."""
    _add_guard(shop, "Default missing prices to 0")
    shop.write("shop/mail.py", "def send(to):\n    return to.strip()\n")
    shop.commit("Fix crash on an address with a space")
    text = (shop.path / "shop/pricing.py").read_text()
    shop.write("shop/pricing.py", text.replace(GUARD, "").replace("(100 - percent) / 100", "(1 - percent)"))
    shop.commit("Take the percentage as a share")
    cut = _shallow(shop, 2)
    said = [_said(cut)]
    for args in (["config", "blame.showRoot", "true"], ["worktree", "add", "-q", "../beside", "HEAD"]):
        subprocess.run(["git", "-C", str(cut), *args], check=True, capture_output=True)
    for found, [note] in (*said, _said(cut.parent / "beside")):
        assert found == [] and "and 2 of the removed or rewritten lines may be older" in note
    for form in ("text", "markdown"):
        res = CliRunner().invoke(cli, ["review", "--repo", str(cut), "HEAD~1..HEAD", "--no-model", "--format", form])
        assert res.exit_code == 0 and res.output.count("a shallow clone") == 1, res.output
    assert _said(shop.path) == ([], [])  # the whole history says who wrote them


def test_a_shallow_clone_still_finds_a_fix_that_its_history_holds(shop):
    fix = _add_guard(shop, "Fix crash on None prices (#12)")
    _remove_guard(shop)
    assert _said(_shallow(shop, 3)) == ([fix], [])
    assert _said(_shallow(shop, 2))[0] == []  # the fix is where the history starts: it may be older


def test_the_first_commit_of_a_whole_history_can_be_the_fix(git_repo):
    """Also in a clone as deep as the history: git lists the first commit as the place of the cut, and nothing is missing."""
    repo = git_repo("young")
    repo.write("shop/pricing.py", base.PRICING)
    fix = repo.commit("Fix crash on None prices")
    line = next(ln for ln in base.PRICING.splitlines(keepends=True) if ln.startswith("    return "))
    _change(repo, "shop/pricing.py", line, "    return 0\n")
    assert _said(repo.path) == _said(_shallow(repo, 2)) == ([fix], [])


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


def test_a_change_that_only_reformats_undoes_nothing_and_is_not_called_unchecked(shop):
    _add_guard(shop, "Fix crash on None prices")
    text = (shop.path / "shop/pricing.py").read_text()
    shop.write("shop/pricing.py", text.replace(GUARD, ""))
    shop.commit("Run black on everything")
    assert _said(shop.path) == _said(_shallow(shop, 2)) == ([], [])
