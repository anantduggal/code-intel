"""why(symbol): the cited timeline from git history, on a small shop repo with a real, crafted history."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from code_intel.advanced import history
from code_intel.advanced.mcp import register_advanced_tools
from code_intel.advanced.why import (
    code_notes,
    format_why,
    is_mechanical,
    parse_refs,
    reasons,
    why,
)
from code_intel.cli import cli
from code_intel.db import GraphStore
from code_intel.tests.graph_fixture import build_python_graph
from code_intel.tests.hermetic_git import GIT_SETTINGS

V1 = '''class Cart:
    def __init__(self, items):
        self.items = items

    def total(self):
        return sum(i.price for i in self.items)
'''
V2 = '''class Cart:
    def __init__(self, items):
        self.items = items

    def total(self):
        return round(sum(i.price for i in self.items), 2)
'''
V3 = '''class Cart:
    def __init__(self, items):
        self.items = items

    def total(self):
        return round(sum(i.price  for i in self.items), 2)
'''
V4 = '''class Cart:
    def __init__(self, items):
        self.items = items

    def total(self):
        paid = [i for i in self.items if i.price > 0]
        return round(sum(i.price  for i in paid), 2)
'''
FINAL = '''class Cart:
    def __init__(self, items):
        self.items = items

    def total(self):
        # NOTE: round once, at the end, because rounding per item drifts by a cent on large carts
        paid = [i for i in self.items if i.price > 0]
        return round(sum(i.price  for i in paid), 2)


def fresh_helper():
    return 1
'''
ADR = "# 0001 Rounding\n\n`Cart.total` rounds once, at the end; see the cart tests.\n"


def _git(repo: Path, *args: str, date: str = "2024-01-01T12:00:00+00:00") -> str:
    env = {**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS, "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_AUTHOR_NAME": "Dana Shop", "GIT_AUTHOR_EMAIL": "dana@example.com",
           "GIT_COMMITTER_NAME": "Dana Shop", "GIT_COMMITTER_EMAIL": "dana@example.com",
           "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}
    return subprocess.run(["git", *args], cwd=repo, check=True, env=env, capture_output=True, text=True).stdout


def _commit(repo: Path, files: dict[str, str], message: str, date: str) -> str:
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    _git(repo, "add", "-A", date=date)
    _git(repo, "commit", "-q", "-m", message, date=date)
    return _git(repo, "rev-parse", "HEAD").strip()


@pytest.fixture(scope="module")
def shop(tmp_path_factory) -> tuple[GraphStore, Path, Path, dict[str, str]]:
    repo = tmp_path_factory.mktemp("why") / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    shas = {
        "intro": _commit(repo, {"shop/cart.py": V1}, "Add cart totals", "2024-01-01T12:00:00+00:00"),
        "round": _commit(repo, {"shop/cart.py": V2},
                         "Round cart totals (#12)\n\nFloats drift by a cent on large carts, so the total is rounded "
                         "once, at the end, to avoid off-by-a-cent receipts.", "2024-02-01T12:00:00+00:00"),
        "black": _commit(repo, {"shop/cart.py": V3}, "apply black", "2024-03-01T12:00:00+00:00"),
    }
    _git(repo, "checkout", "-q", "-b", "free-items")
    shas["free"] = _commit(repo, {"shop/cart.py": V4}, "Skip free items in totals\n\nFixes #7. Coupons must not "
                           "count as paid items.", "2024-04-01T12:00:00+00:00")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "free-items", "-m", "Merge pull request #15 from dana/free-items",
         date="2024-04-02T12:00:00+00:00")
    _commit(repo, {".git-blame-ignore-revs": f"# black\n{shas['black']}\n", "docs/adr/0001-rounding.md": ADR},
            "Ignore the black pass in blame; ADR for rounding", "2024-05-01T12:00:00+00:00")
    shas["note"] = _commit(repo, {"shop/cart.py": FINAL}, "Explain the rounding order",
                           "2024-06-01T12:00:00+00:00")
    graph = build_python_graph(repo, {"shop/cart.py": FINAL})
    db = repo / ".code-intel" / "graph.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    adapter = GraphStore(db)
    adapter.init_db()
    adapter.bulk_load(graph)
    return adapter, repo, db, shas


def test_timeline_cites_intro_prs_refs_reasons_notes_and_docs(shop) -> None:
    adapter, repo, _, shas = shop
    r = why(adapter, "Cart.total", {"": repo})
    assert r.mode == "history" and r.path == "shop/cart.py"
    assert r.introduced is not None and r.introduced.sha == shas["intro"]
    by = {c.sha: c for c in r.commits}
    assert by[shas["round"]].pr == 12 and by[shas["round"]].pr_via == "subject"
    assert by[shas["free"]].pr == 15 and by[shas["free"]].pr_via == "merge"  # came in through the merge commit
    assert by[shas["free"]].refs == ["#7"]
    assert any("rounded once" in s for s in by[shas["round"]].reasons)
    assert by[shas["black"]].mechanical and by[shas["black"]].lines_today == 0  # blame skips the ignored rev
    assert by[shas["note"]].lines_today == 1
    assert [n.tag for n in r.code_notes] == ["NOTE"]
    assert [d.path for d in r.docs] == ["docs/adr/0001-rounding.md"]
    text = format_why(r)
    assert "Introduced 2024-01-01" in text and "PR #12" in text and "PR #15" in text and "refs #7" in text
    assert "1 mechanical:" in text and "apply black" in text
    assert "shop/cart.py:6 NOTE:" in text and "docs/adr/0001-rounding.md:3" in text


def test_slow_local_git_still_resolves_the_merge_pr(shop, monkeypatch) -> None:
    adapter, repo, _, shas = shop
    elapsed = 0.0
    run = history.run_git_bytes

    def slow(cwd, command, *args, **kwargs):
        nonlocal elapsed
        answer = run(cwd, command, *args, **kwargs)
        if command == "blame":
            elapsed = 8.5
        if command == "name-rev":
            elapsed += 2
        return answer

    monkeypatch.setattr(history, "time", SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(history, "run_git_bytes", slow)
    result = why(adapter, "Cart.total", {"": repo})
    assert elapsed == 10.5
    assert next(c.pr for c in result.commits if c.sha == shas["free"]) == 15


def test_detached_head_finds_the_same_merge_pr(shop) -> None:
    adapter, repo, _, shas = shop
    _git(repo, "checkout", "-q", "--detach")
    try:
        r = why(adapter, "Cart.total", {"": repo})
        by = {c.sha: c for c in r.commits}
        assert by[shas["free"]].pr == 15 and by[shas["free"]].pr_via == "merge"
    finally:
        _git(repo, "checkout", "-q", "main")


def test_a_merge_titled_after_its_pr_gives_its_commits_that_pr(tmp_path) -> None:
    """A repository that merges with the PR's title ("Skip free items (#21)") and never writes "Merge pull request":
    the commit the merge brought in gets PR #21, on a branch and on a detached HEAD."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _commit(repo, {"shop/cart.py": V1}, "Add cart totals", "2024-01-01T12:00:00+00:00")
    _git(repo, "checkout", "-q", "-b", "free-items")
    free = _commit(repo, {"shop/cart.py": V4}, "Skip free items in totals", "2024-04-01T12:00:00+00:00")
    _git(repo, "checkout", "-q", "main")
    _git(repo, "merge", "-q", "--no-ff", "free-items", "-m", "Skip free items in totals (#21)",
         date="2024-04-02T12:00:00+00:00")
    graph = build_python_graph(repo, {"shop/cart.py": V4})
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    by = {c.sha: c for c in why(adapter, "Cart.total", {"": repo}).commits}
    assert by[free].pr == 21 and by[free].pr_via == "merge"
    _git(repo, "checkout", "-q", "--detach")
    by = {c.sha: c for c in why(adapter, "Cart.total", {"": repo}).commits}
    assert by[free].pr == 21 and by[free].pr_via == "merge"


def test_blame_fallback_on_timeout_and_without_history(shop) -> None:
    adapter, repo, _, shas = shop
    full = why(adapter, "Cart.total", {"": repo})
    timed_out = why(adapter, "Cart.total", {"": repo}, timeout_s=1e-6)
    assert timed_out.mode == "blame" and "stopped after" in timed_out.note
    blame = why(adapter, "Cart.total", {"": repo}, history=False)
    assert blame.mode == "blame"
    assert {c.sha for c in blame.commits} <= {c.sha for c in full.commits}
    assert shas["note"] in {c.sha for c in blame.commits}
    assert "Oldest commit that still owns a line" in format_why(blame)


def test_a_shallow_clone_says_so(shop, tmp_path) -> None:
    adapter, repo, _, _ = shop
    clone = tmp_path / "shallow"
    _git(tmp_path, "clone", "-q", "--depth", "1", f"file://{repo}", str(clone))
    r = why(adapter, "Cart.total", {"": clone})
    assert "shallow clone" in r.note and len(r.commits) == 1
    assert "shallow clone" in format_why(r)


def test_uncommitted_and_unknown(shop) -> None:
    adapter, repo, _, _ = shop
    r = why(adapter, "fresh_helper", {"": repo})
    assert r.node is not None and r.introduced is not None  # committed in the last commit
    missing = why(adapter, "Cart.nothing_here", {"": repo})
    assert missing.node is None and "No symbol matches the name `Cart.nothing_here`" in format_why(missing)


def test_message_parsing() -> None:
    assert parse_refs("Fixed #12345 -- Made the admin faster.") == ["#12345"]
    assert parse_refs("Refs #1, #2 and #3. See https://github.com/pallets/click/issues/201") == [
        "#1", "#2", "#3", "https://github.com/pallets/click/issues/201"]
    assert parse_refs("gh-118 follow-up") == ["gh-118"]
    assert parse_refs("Bump item #1 to the top") == []  # a bare number with no verb is not a reference
    assert is_mechanical("apply black") and is_mechanical("Fix typos in docs") and is_mechanical("add typing annotations")
    assert not is_mechanical("Format the total as currency") and not is_mechanical("Fixed #1 -- Formatted output")
    # A Conventional Commits "style" type is mechanical, scoped or not; other types and the word alone are not.
    assert is_mechanical("style: format ratchet over the no-op fast path") and is_mechanical("style(mcp): sort imports")
    assert is_mechanical("style!: type ratchet") and is_mechanical("Style(tree): format with black")
    assert not is_mechanical("fix(style): keep the theme's colours") and not is_mechanical("styles: add dark mode")
    got = reasons("Skip free items", "Coupons must not count as paid items.\n\nSigned-off-by: Dana <d@example.com>")
    assert got == ["Coupons must not count as paid items."]


def test_code_notes_follow_the_language() -> None:
    py = ["def f(a, b, **kwargs):", "    # HACK: the API sends cents as strings", "    return a * b  # never None here"]
    notes = code_notes(py, "shop/x.py", 1, 3)
    assert [(n.line, n.tag) for n in notes] == [(2, "HACK"), (3, "why")]
    ts = ["function f() {", "  // TODO: drop once the v2 API is gone", "  return a * b;", "}"]
    assert [n.tag for n in code_notes(ts, "web/x.ts", 1, 4)] == ["TODO"]


def test_mcp_and_cli(shop) -> None:
    adapter, repo, db, _ = shop

    class _MCP:
        def __init__(self) -> None:
            self.tools = {}

        def add_tool(self, fn, name):
            self.tools[name] = fn

    mcp = _MCP()
    assert "why" in register_advanced_tools(mcp, adapter, repo_path=str(repo), enabled=["why"], db_path=db)
    text = asyncio.run(mcp.tools["why"]("Cart.total"))
    assert "PR #15" in text
    runner = CliRunner()
    out = runner.invoke(cli, ["why", "Cart.total", "--db", str(db), "--repo", str(repo)])
    assert out.exit_code == 0, out.output
    assert "Introduced 2024-01-01" in out.output
    data = json.loads(runner.invoke(cli, ["why", "Cart.total", "--db", str(db), "--json"]).output)
    assert data["mode"] == "history" and data["introduced"]["subject"] == "Add cart totals"
    assert runner.invoke(cli, ["why", "nothing_here", "--db", str(db)]).exit_code == 2
