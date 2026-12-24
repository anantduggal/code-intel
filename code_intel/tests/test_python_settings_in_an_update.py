"""An edit of a Python project's settings builds the whole graph only where it moves an import."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.review.snapshot import SnapshotBuilder
from code_intel.tests.differential import Repo, StepResult, run_replay
from pipeline.repo_files import RepoReads

FILES = {
    "pyproject.toml": '[project]\nname = "kiosk"\nversion = "1.0"\ndependencies = ["click"]\n\n[tool.setuptools.packages.find]\nwhere = ["python"]\n',
    "setup.cfg": "[metadata]\nversion = 1.0\n",
    "legacy/setup.py": 'from setuptools import setup\n\nsetup(name="till", version="1", package_dir={"till": "code"}, packages=["till"])\n',
    "legacy/code/__init__.py": "",
    "legacy/code/cash.py": "def count():\n    return 1\n",
    "python/kiosk/__init__.py": "",
    "python/kiosk/cart.py": "from kiosk.tax import rate\n\n\ndef total():\n    return rate()\n",
    "python/kiosk/tax.py": "def rate():\n    return 1\n",
    "scripts/run.py": "import till.cash\n\nfrom kiosk.cart import total\n\n\ndef main():\n    till.cash.count()\n    return total()\n",
    **{f"pad/m{i}.py": f"def f{i}():\n    return {i}\n" for i in range(12)},
}


def _edited(path: str, old: str, new: str) -> tuple[str, str]:
    assert old in FILES[path]
    return path, FILES[path].replace(old, new)


SAYS_THE_SAME = {
    "a version": _edited("pyproject.toml", 'version = "1.0"', 'version = "1.1"'),
    "a dependency": _edited("pyproject.toml", '["click"]', '["click>=8", "rich"]'),
    "a script": _edited("pyproject.toml", "\n[tool", '\n[project.scripts]\nkiosk = "kiosk.cart:total"\n\n[tool'),
    "a version in setup.cfg": _edited("setup.cfg", "1.0", "1.1"),
    "a version in setup.py": _edited("legacy/setup.py", 'version="1"', 'version="2"'),
}
MOVES = {
    "the folder of the packages": _edited("pyproject.toml", '["python"]', '["lib"]'),
    "a package by another name": _edited("legacy/setup.py", '"till"', '"desk"'),
    "what pytest takes for a test": _edited(
        "pyproject.toml", "\n[tool", '\n[tool.pytest.ini_options]\npython_files = ["cart*.py"]\n\n[tool'
    ),
}


def _step(tmp_path: Path, change: tuple[str, str]) -> StepResult:
    def write(repo: Repo) -> None:
        for path, text in FILES.items():
            repo.write(path, text)

    [step] = run_replay(tmp_path, [("files", write), ("change", lambda repo: repo.write(*change))])[1:]
    assert step.diff.empty and step.db_diff == "" and step.strict == [], (step.diff.summary(), step.db_diff)
    return step


@pytest.mark.parametrize("name", SAYS_THE_SAME)
def test_an_edit_that_moves_no_import_is_an_update(tmp_path: Path, name: str) -> None:
    assert _step(tmp_path, SAYS_THE_SAME[name]).incremental_path_taken


@pytest.mark.parametrize("name", MOVES)
def test_an_edit_that_moves_imports_builds_everything(tmp_path: Path, name: str) -> None:
    assert not _step(tmp_path, MOVES[name]).incremental_path_taken


@pytest.mark.parametrize(("name", "updated"), [("a version", True), ("the folder of the packages", False)])
def test_a_review_goes_by_the_same(git_repo, tmp_path: Path, name: str, updated: bool) -> None:
    repo = git_repo()
    for path, text in FILES.items():
        repo.write(path, text)
    base = repo.commit("shop")
    repo.write(*(SAYS_THE_SAME | MOVES)[name])
    head, events = repo.commit("change"), []
    with SnapshotBuilder(repo.path, tmp_path / "cache", events.append) as builder:
        builder.pair(base, head)
    assert (f"Review graph refreshed from {base[:12]} to {head[:12]}" in events) == updated, events


def test_the_answers_are_kept_as_they_are() -> None:
    reads = RepoReads(python_names=frozenset({"kiosk"}), python_folders={"": frozenset({"python/"}), "legacy": frozenset()})
    kept = RepoReads.from_json(reads.to_json())
    assert (kept.python_names, kept.python_folders) == (reads.python_names, reads.python_folders)
    assert RepoReads.from_json(RepoReads().to_json()).python_names is None
