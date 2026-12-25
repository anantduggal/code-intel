"""Exercise the release script in an isolated checkout, including its exit status."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.tests.conftest import GitRepo

pytestmark = pytest.mark.measuring

SCRIPT = Path(__file__).resolve().parents[2] / "tools/changelog.py"
BASE = "# Changelog\n\n## Unreleased\n\n### Added\n- Old.\n\n### Fixed\n- Previous.\n\n## v1\n\n### Added\n- Original.\n"


def run(root: Path, *args: str, heads: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], cwd=root, input=heads, text=True, capture_output=True)


def test_preview_and_apply_combine_every_entry_once(tmp_path: Path) -> None:
    log = tmp_path / "CHANGELOG.md"
    log.write_text(BASE)
    changes = tmp_path / "changes"
    changes.mkdir()
    (changes / "z.md").write_text("Added\n\n- Last.\n  More detail.\n")
    (changes / "a.md").write_text("Added\n- First.")
    (changes / "b.md").write_text("Fixed\n- Repair.\n")
    expected = BASE.replace("- Old.", "- First.\n- Last.\n  More detail.\n- Old.").replace("- Previous.", "- Repair.\n- Previous.")
    preview = run(tmp_path)
    assert preview.returncode == 0, preview.stderr
    assert preview.stdout == expected and log.read_text() == BASE
    assert len(list(changes.iterdir())) == 3
    for _ in range(2):
        result = run(tmp_path, "--apply")
        assert result.returncode == 0, result.stderr
        assert log.read_text() == expected and not list(changes.iterdir())


@pytest.mark.parametrize(
    "bad",
    ["", "Unknown\n- Text", "Fixed\n-", "Fixed\n-  \n  Detail", "Added\nA paragraph", "Fixed\n- First\n- Second", "Added\n- A\n## v1"],
)
def test_malformed_entry_stops_before_any_write(tmp_path: Path, bad: str) -> None:
    (tmp_path / "CHANGELOG.md").write_text(BASE)
    (tmp_path / "changes").mkdir()
    (tmp_path / "changes/a.md").write_text("Added\n- Fine.")
    (tmp_path / "changes/b.md").write_text(bad)
    result = run(tmp_path, "--apply")
    assert result.returncode == 1 and "b.md" in result.stderr
    assert (tmp_path / "CHANGELOG.md").read_text() == BASE
    assert (tmp_path / "changes/a.md").read_text() == "Added\n- Fine."
    assert (tmp_path / "changes/b.md").read_text() == bad


def test_a_pr_adds_one_entry_and_leaves_the_base_alone(tmp_path: Path) -> None:
    repo = GitRepo(tmp_path / "repo")
    repo.write("CHANGELOG.md", BASE)
    base = repo.commit("base")
    repo.write("a.py", "x = 1")
    repo.commit("code")
    assert run(repo.path, "--base", base).returncode == 1
    repo.write("changes/a.md", "Fixed\n- One.")
    repo.commit("entry")
    checked = run(repo.path, "--base", base)
    assert checked.returncode == 0 and not checked.stdout
    repo.write("changes/b.md", "Fixed\n- Two.")
    repo.commit("second")
    assert run(repo.path, "--base", base).returncode == 1
    repo.remove("changes/b.md")
    repo.write("CHANGELOG.md", BASE + "\n")
    repo.commit("edited base")
    assert run(repo.path, "--base", base).returncode == 1


def test_a_pr_may_write_in_the_short_version_and_nowhere_else_in_the_log(tmp_path: Path) -> None:
    repo = GitRepo(tmp_path / "repo")
    repo.write("CHANGELOG.md", BASE)
    base = repo.commit("base")
    short = BASE.replace("## Unreleased", "## The short version\n\n### 2 May\n\n- One command more.\n\n## Unreleased")
    repo.write("CHANGELOG.md", short)
    repo.commit("no entry")
    assert run(repo.path, "--base", base).returncode == 1
    repo.write("changes/a.md", "Added\n- First.")
    repo.commit("with its entry")
    checked = run(repo.path, "--base", base)
    assert checked.returncode == 0, checked.stderr
    assert run(repo.path).stdout == short.replace("- Old.", "- First.\n- Old.")
    repo.write("CHANGELOG.md", short.replace("- Previous.", "- Another."))
    repo.commit("an entry of somebody else")
    assert run(repo.path, "--base", base).returncode == 1


def test_stacked_pr_owns_one_entry_above_the_nearest_open_parent(tmp_path: Path) -> None:
    repo = GitRepo(tmp_path / "repo")
    repo.write("CHANGELOG.md", BASE)
    repo.commit("base")
    repo.git("switch", "-c", "stack")
    repo.write("changes/a.md", "Added\n- First.")
    first = repo.commit("first PR")
    repo.write("changes/b.md", "Fixed\n- Second.")
    parent = repo.commit("second PR")
    repo.write("changes/c.md", "Fixed\n- Third.")
    repo.commit("third PR note")
    repo.write("code.py", "x = 1")
    child = repo.commit("third PR code")
    repo.git("switch", "main")
    repo.write("CHANGELOG.md", BASE + "\n")
    base = repo.commit("main moved")
    repo.git("merge", "--no-ff", "-m", "PR merge", child)
    assert run(repo.path, "--pull-request", heads=f"{first}\n{base}\n{child}\n{parent}\n").returncode == 0
    assert run(repo.path, "--pull-request", heads=f"{child}\n{first}\n").returncode == 1
    assert run(repo.path, "--pull-request", heads=f"{child}\n").returncode == 1


def test_inheriting_a_note_does_not_count_as_adding_one(tmp_path: Path) -> None:
    repo = GitRepo(tmp_path / "repo")
    repo.write("CHANGELOG.md", BASE)
    repo.commit("base")
    repo.git("switch", "-c", "child")
    repo.write("changes/parent.md", "Fixed\n- Parent.")
    parent = repo.commit("parent PR")
    repo.write("code.py", "x = 1")
    child = repo.commit("child PR")
    repo.git("switch", "main")
    repo.git("merge", "--no-ff", "-m", "PR merge", child)
    assert run(repo.path, "--pull-request", heads=f"{child}\n").returncode == 0
    assert run(repo.path, "--pull-request", heads=f"{parent}\n{child}\n").returncode == 1
