"""The repository's rules for contributors, read from the base side, and the requirements a diff can be checked on."""

from __future__ import annotations

import json

from click.testing import CliRunner

from code_intel.qa.rules import RULE, RuleFile, check_rule_requirements, requirements, rule_files
from code_intel.review.checks import ALL_CHECKS
from code_intel.review.cli import review_command
from code_intel.review.engine import review
from code_intel.review.snapshot import SnapshotBuilder

CHECKS = (*ALL_CHECKS, check_rule_requirements)
TEMPLATE = """<!--
- Add tests that demonstrate the correct behavior of the change.
- Add an entry in CHANGES.rst summarizing the change.
- Add `.. versionchanged::` entries in any relevant code docs.
-->
"""
LIB = "def area(w, h):\n    return w * h\n"
EXPORTS = 'from lib.geometry import area\n\n__all__ = ["area"]\n'


def _repo(git_repo, rules: dict[str, str]):
    repo = git_repo("lib")
    for path, text in {"lib/geometry.py": LIB, "tests/test_geometry.py": "def test_area():\n    pass\n", **rules}.items():
        repo.write(path, text)
    repo.commit("base")
    return repo


def _unmet(repo) -> list[str]:
    report = review(repo.path, "HEAD~1..HEAD", checks=CHECKS)
    found = [f for f in report.findings if f.rule == RULE]
    assert len(found) <= 1  # one note per change
    return sorted(found[0].facts["requirements"]) if found else []


def test_rule_files_are_found_by_name_with_a_hash(git_repo):
    repo = _repo(
        git_repo,
        {
            "AGENTS.md": "Do not comment on style.\n",
            ".github/pull_request_template.md": TEMPLATE,
            "docs/contributing.rst": "Write tests.\n",
            "rules/python.md": "x\n",
            "README.md": "no\n",
        },
    )
    with SnapshotBuilder(repo.path) as sb:
        files = rule_files(sb.at("HEAD"))
    assert [f.path for f in files] == [".github/pull_request_template.md", "AGENTS.md", "docs/contributing.rst", "rules/python.md"]
    assert all(len(f.sha256) == 64 for f in files)
    assert [(r.kind, r.line) for r in requirements(files)] == [("tests", 2), ("changelog", 3), ("versionchanged", 4)]


def test_a_code_change_that_skips_the_stated_requirements_is_noted(git_repo):
    repo = _repo(git_repo, {".github/pull_request_template.md": TEMPLATE, "lib/__init__.py": EXPORTS})
    repo.write("lib/geometry.py", LIB + "\n\ndef perimeter(w, h):\n    return 2 * (w + h)\n")
    repo.write("lib/__init__.py", EXPORTS.replace('"area"', '"area", "perimeter"').replace("import area", "import area, perimeter"))
    repo.commit("add perimeter")
    assert _unmet(repo) == ["changelog", "tests", "versionchanged"]


def test_a_change_that_meets_them_is_quiet(git_repo):
    repo = _repo(git_repo, {".github/pull_request_template.md": TEMPLATE, "CHANGES.rst": "Changes\n"})
    repo.write("lib/geometry.py", LIB + '\n\ndef perimeter(w, h):\n    """.. versionadded:: 2.0"""\n    return 2 * (w + h)\n')
    repo.write("tests/test_geometry.py", "def test_area():\n    pass\n\n\ndef test_perimeter():\n    pass\n")
    repo.write("CHANGES.rst", "Changes\n\n- perimeter\n")
    repo.commit("add perimeter")
    assert _unmet(repo) == []


def test_without_rule_files_or_without_a_code_change_nothing_is_asked(git_repo):
    repo = _repo(git_repo, {})
    repo.write("lib/geometry.py", LIB.replace("w * h", "h * w"))
    repo.commit("edit")
    assert _unmet(repo) == []
    repo = _repo(git_repo, {".github/pull_request_template.md": TEMPLATE})
    repo.write("README.md", "docs\n")
    repo.commit("docs")
    assert _unmet(repo) == []


def test_the_rules_come_from_the_base_side(git_repo):
    # a change that deletes the template is still judged by it
    repo = _repo(git_repo, {".github/pull_request_template.md": TEMPLATE})
    repo.remove(".github/pull_request_template.md")
    repo.write("lib/geometry.py", LIB.replace("w * h", "h * w"))
    repo.commit("drop the template")
    assert _unmet(repo) == ["changelog", "tests"]


def test_rule_files_a_source_archive_leaves_out_still_count(git_repo):
    # export-ignore keeps .github out of `git archive` (the review's snapshot), not out of the repository's rules
    repo = _repo(git_repo, {".github/pull_request_template.md": TEMPLATE, ".gitattributes": ".github export-ignore\n"})
    with SnapshotBuilder(repo.path) as sb:
        snap = sb.at("HEAD")
        assert ".github/pull_request_template.md" not in snap.files
        assert [f.path for f in rule_files(snap)] == [".github/pull_request_template.md"]


def test_review_rules_flag_adds_the_note_and_is_off_by_default(git_repo):
    repo = _repo(git_repo, {".github/pull_request_template.md": TEMPLATE})
    repo.write("lib/geometry.py", LIB.replace("w * h", "h * w"))
    repo.commit("edit")
    runner = CliRunner()

    def rules(*flags: str) -> list[str]:
        res = runner.invoke(
            review_command, ["--no-model", "HEAD~1..HEAD", "--repo", str(repo.path), "--format", "json", "--no-cache", *flags]
        )
        assert res.exit_code == 0, res.output
        return [f["rule"] for f in json.loads(res.output)["findings"] if f["rule"] == RULE]

    assert rules() == []
    assert rules("--rules") == [RULE]


def test_a_requirement_wrapped_over_lines_is_quoted_whole():
    text = "- Add tests that demonstrate the correct behavior of the change. Tests\n  should fail without the change.\n- Next item.\n"
    [r] = requirements([RuleFile("t.md", "0" * 64, text)])
    assert r.sentence == "Add tests that demonstrate the correct behavior of the change. Tests should fail without the change."
    assert r.line == 1


def test_a_requirement_below_a_form_feed_keeps_its_line():
    [r] = requirements([RuleFile("t.md", "0" * 64, "# Rules \f for all\n\n- Add tests for every change.\n")])
    assert r.line == 3
