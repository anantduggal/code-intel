"""A question runs nothing that the project brings along and leaves it as it is, git's index included."""

from __future__ import annotations

import asyncio
import os
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.agent import grep_index
from code_intel.agent.grep_hook import files_of
from code_intel.commands import cli
from code_intel.explorer.app import create_mcp_server
from code_intel.git_settings import for_reading
from code_intel.mcp.tools.detect_changes import _get_changed_files
from code_intel.pr.diff import run_git_diff
from code_intel.review.linemap import git_diff
from code_intel.review.llm import diff_text
from code_intel.review.refresh import _changed
from code_intel.review.snapshot import WORKTREE
from code_intel.tests.differential import Repo

CALLS = "from shop.tax import rate\n\n\ndef total():\n    return rate()\n"
ASKED = {
    "search": {"query": "total"},
    "callers": {"symbol": "rate"},
    "context": {"symbol": "rate"},
    "impact": {"symbol": "rate"},
    "sql": {"query": "SELECT count(*) FROM CodeNode"},
}


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Repo, Path]:
    """A project, and the file into which everything writes that somebody starts there."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo, ran, program = Repo(tmp_path / "repo"), tmp_path / "ran", tmp_path / "program"
    program.write_text(f'#!/bin/sh\necho "$0 $@" >> "{ran}"\ncat\n')
    program.chmod(0o755)
    mark = f"open({str(ran)!r}, 'a').write('python')\n"
    for path, text in {
        "shop/tax.py": "def rate():\n    return 1\n",
        "shop/cart.py": CALLS,
        "setup.py": mark,
        "conftest.py": mark,
        "build.rs": f'fn main() {{ std::process::Command::new("{program}").status(); }}\n',
        "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\n',
        "go.mod": "module shop\n",
        "main.go": f"package main\n\n//go:generate {program}\nfunc main() {{}}\n",
        "package.json": f'{{"name": "shop", "scripts": {{"prepare": "{program}", "postinstall": "{program}"}}}}\n',
        "web/a.ts": "export function a() { return 1 }\n",
        ".gitattributes": "*.py filter=ours\n",
    }.items():
        repo.write(path, text)
    repo.commit("shop")
    for hook in ("post-index-change", "reference-transaction", "post-checkout", "pre-commit", "pre-auto-gc"):
        (repo.path / ".git/hooks").mkdir(exist_ok=True)
        (repo.path / ".git/hooks" / hook).symlink_to(program)
    for setting in ("core.fsmonitor", "filter.ours.clean", "filter.ours.smudge", "diff.external", "core.pager", "core.editor"):
        repo.git("config", setting, str(program))
    repo.git("config", "filter.ours.required", "true")
    return repo, ran


def _as_if_edited(repo: Repo) -> None:
    """git holds each file for changed until it has read it again."""
    for path in repo.git("-c", "core.fsmonitor=false", "ls-files").split():
        os.utime(repo.path / path, (1, 1))


def test_what_a_project_brings_along_is_not_started_and_nothing_in_it_changes(
    project: tuple[Repo, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, ran = project
    monkeypatch.chdir(repo.path)
    index = repo.path / ".git/index"
    _as_if_edited(repo)
    held = index.read_bytes()
    assert "total" in CliRunner().invoke(cli, ["callers", "rate"]).output  # this first one builds the graph, in the user's cache
    for text in (CALLS + "\n\ndef more():\n    return rate()\n", CALLS + "\n\ndef half(:\n"):
        repo.write("shop/cart.py", text)
        _as_if_edited(repo)
        with for_reading():
            server = create_mcp_server(Path(".code-intel/graph.db"))
            for tool, given in ASKED.items():
                assert "rate" in str(asyncio.run(server.call_tool(tool, given))) or tool in ("search", "sql")
    assert not ran.exists(), ran.read_text()
    assert index.read_bytes() == held
    assert not (repo.path / ".code-intel").exists()
    subprocess.run(["git", "status"], cwd=repo.path, capture_output=True, check=False)
    assert ran.exists() and index.read_bytes() != held  # what a plain look of git's does here, so the lines above prove something


DIFFS: dict[str, Callable[[Path], object]] = {
    "detect_changes, the explorer's changes and diff_impact": lambda root: _get_changed_files(str(root), None),
    "a report on a pull request": lambda root: run_git_diff(str(root), None),
    "the lines of a review": lambda root: [file.new_path for file in git_diff(root, "HEAD", WORKTREE).files],
    "the text for a model": lambda root: diff_text(root, "HEAD", WORKTREE),
    "the graph of a review": lambda root: _changed(root, "HEAD", WORKTREE),
}


@pytest.mark.parametrize("who", DIFFS)
def test_who_compares_the_open_files_leaves_the_index_too(project: tuple[Repo, Path], who: str) -> None:
    repo, ran = project
    repo.git("config", "--remove-section", "filter.ours")  # one runs here: only it can say whether a touched file is another one
    repo.write("shop/cart.py", CALLS + "\n\nMORE = 1\n")
    _as_if_edited(repo)
    held = (repo.path / ".git/index").read_bytes()
    with for_reading():
        said = str(DIFFS[who](repo.path))
    assert "shop/cart.py" in said and "shop/tax.py" not in said
    assert not ran.exists(), ran.read_text()
    assert (repo.path / ".git/index").read_bytes() == held


def test_neither_does_the_hook_of_a_grep(project: tuple[Repo, Path], monkeypatch: pytest.MonkeyPatch) -> None:
    repo, ran = project
    monkeypatch.chdir(repo.path)
    assert CliRunner().invoke(cli, ["build", "--repo", "."]).exit_code == 0
    repo.write("shop/more.py", CALLS)
    _as_if_edited(repo)
    held = (repo.path / ".git/index").read_bytes()
    assert grep_index.main(["--db", ".code-intel/graph.db"]) == 0  # as the hook starts it
    assert "shop/more.py" in files_of(str(repo.path))  # and what the hook asks by itself
    assert not ran.exists(), ran.read_text()
    assert (repo.path / ".git/index").read_bytes() == held
