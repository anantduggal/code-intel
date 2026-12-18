"""A git ref from a caller can never be read by git as an option (``--output=<path>`` writes a file)."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from code_intel.gitref import BadRef, NotARepository, check_ref
from code_intel.mcp.tools.detect_changes import _get_changed_files
from code_intel.synthesis.assembler import _git_log_commits
from code_intel.tests.mcp_fixture import release_databases  # noqa: F401

pytestmark = pytest.mark.usefixtures("release_databases")

ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com"}


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, env=ENV, check=True, capture_output=True)


@pytest.fixture(autouse=True)
def _no_user_git_config(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> Path:
    """One repo for the module (no test changes it): two commits and an unstaged edit."""
    repo = tmp_path_factory.mktemp("s2") / "shop"
    (repo / "shop").mkdir(parents=True)
    _git(repo, "init", "-q")
    (repo / "shop" / "cart.py").write_text("def add_item(cart, item):\n    cart.append(item)\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "cart")
    (repo / "shop" / "checkout.py").write_text("def checkout(cart):\n    return sum(cart)\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "checkout")
    (repo / "shop" / "cart.py").write_text("def add_item(cart, item):\n    cart.insert(0, item)\n")
    return repo


INJECTIONS = ["--output={target}", "-o{target}", " --output={target}", "--output={target}..HEAD"]


@pytest.mark.parametrize("ref", INJECTIONS)
def test_changed_files_refuses_option_refs(repo, ref):
    target = repo.parent / "written.txt"
    with pytest.raises(BadRef):
        _get_changed_files(str(repo), ref.format(target=target))
    assert not target.exists()


@pytest.mark.parametrize("ref", INJECTIONS)
def test_git_log_refuses_option_refs(repo, ref):
    target = repo.parent / "written.txt"
    assert _git_log_commits(repo, ref.format(target=target)) == []
    assert not target.exists()


@pytest.mark.parametrize("ref", ["HEAD", "HEAD~1", "HEAD~1..HEAD", "HEAD~1...HEAD", "HEAD~1..", "..HEAD"])
def test_real_refs_and_ranges_pass(repo, ref):
    check_ref(str(repo), ref)


@pytest.mark.parametrize("ref", ["", "  ", "no-such-branch", "HEAD..no-such", "a..b..c", "..", "HEAD\nHEAD", "-p"])
def test_bad_refs_are_named(repo, ref):
    with pytest.raises(BadRef):
        check_ref(str(repo), ref)


def test_a_range_diffs_as_before(repo):
    assert _get_changed_files(str(repo), "HEAD~1..HEAD") == ["shop/checkout.py"]
    assert _get_changed_files(str(repo), None) == ["shop/cart.py"]


def test_a_folder_with_no_repository_is_named_never_an_unknown_ref_or_no_changes(repo, tmp_path):
    from code_intel.gitref import bad_ref_message
    from code_intel.mcp.tools.detect_changes import format_detect_changes

    tree = tmp_path / "exported"  # a tree exported from a commit: its files, no .git
    tree.mkdir()
    for ref in ("HEAD", "HEAD~1..HEAD"):
        with pytest.raises(NotARepository):
            check_ref(str(tree), ref)
    with pytest.raises(NotARepository):  # the working tree against HEAD: no diff to read, not an empty one
        _get_changed_files(str(tree), None)
    text = format_detect_changes(None, str(tree), None, "")  # type: ignore[arg-type]  # fails before the graph
    assert text.startswith("**No git repository:**") and "No changes detected" not in text
    with pytest.raises(BadRef) as unknown:  # in a repository, an unknown ref is still that
        check_ref(str(repo), "no-such-branch")
    assert not isinstance(unknown.value, NotARepository) and "Bad ref" in bad_ref_message(unknown.value)


@pytest.mark.parametrize("tool", ["detect_changes", "diff_impact"])
def test_mcp_tools_reject_option_refs_and_say_bad_ref(repo, tool, monkeypatch):
    from code_intel.db import KuzuAdapter
    from code_intel.explorer.app import create_mcp_server

    monkeypatch.setenv("CODE_INTEL_TOOLS", "all")
    db = repo / ".code-intel" / "graph.db"
    if not db.exists():
        db.parent.mkdir(exist_ok=True)
        KuzuAdapter(db).init_db()
    mcp = create_mcp_server(db)
    target = repo.parent / "written.txt"
    for ref in (f"--output={target}", "no-such-branch"):
        out = asyncio.run(mcp.call_tool(tool, {"ref": ref}))
        content = getattr(out, "content", None) or (out[0] if isinstance(out, tuple) else out)
        text = "".join(getattr(c, "text", "") for c in content)
        assert "Bad ref" in text and "No changes detected" not in text
    assert not target.exists()
