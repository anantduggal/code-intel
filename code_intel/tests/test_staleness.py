"""A reader is told by every answer how far the graph is behind the repository, also when commits come later."""

import asyncio
import json
import os
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from click.testing import CliRunner
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from code_intel.cli import cli
from code_intel.db import KuzuAdapter
from code_intel.explorer.app import create_mcp_server
from code_intel.freshness.revisions import CURRENT_FILE, DEFAULT_KEEP, graph_dir, resolve_graph
from code_intel.mcp import staleness
from code_intel.tests.shop import FILES, WEB, Shop, _git, tool_text
from code_intel.tests.test_skills_sites_languages import committed_repo


@pytest.fixture(autouse=True)
def _git_has_time(monkeypatch: pytest.MonkeyPatch) -> None:
    """On a busy machine git can need more than an answer waits for it. The tests of that limit set their own."""
    monkeypatch.setattr(staleness, "WAIT", 60.0)


def last_line(server: FastMCP, tool: str, **arguments: str) -> str:
    return tool_text(server, tool, arguments).splitlines()[-1]


def resource(server: FastMCP) -> str:
    (content,) = asyncio.run(server.read_resource("repo://staleness"))
    return str(content.content)


@pytest.mark.parametrize("shared", [False, True], ids=["follows the published graph", "a shared adapter"])
def test_every_answer_tells_how_far_the_graph_is_behind(tmp_path: Path, shared: bool) -> None:
    shop = Shop(tmp_path, FILES)
    shop.build()
    adapter = None
    if shared:
        adapter = KuzuAdapter(resolve_graph(shop.db))
        adapter.init_db(read_only=True)
    server = create_mcp_server(shop.db, repo_path=shop.repo, adapter=adapter)
    questions = {
        "callers": {"symbol": "total"},
        "context": {"symbol": "total"},
        "search": {"query": "total"},
        "impact": {"symbol": "no_such_name"},
    }
    assert all("behind HEAD" not in tool_text(server, tool, words) for tool, words in questions.items())
    assert "Commits behind HEAD:** 0" in resource(server)
    for behind in ("1 commit behind", "2 commits behind"):  # while the server runs
        shop.append("shop/other.py")
        shop.commit()
        for tool, words in questions.items():
            assert behind in last_line(server, tool, **words), tool
    assert "Commits behind HEAD:** 2" in resource(server) and "- shop/other.py" in resource(server)


def test_a_clone_that_lacks_the_commit_of_the_build_is_not_called_up_to_date(tmp_path: Path) -> None:
    shop, early = Shop(tmp_path, FILES), tmp_path / "early"
    _git(shop.repo, "clone", "-q", ".", str(early))
    shop.append("shop/other.py")
    shop.commit()
    shop.build()
    server = create_mcp_server(shop.db, repo_path=early)
    assert "built at" in last_line(server, "callers", symbol="total") and "Commits behind HEAD:** unknown" in resource(server)


@pytest.mark.parametrize("layout", ["revisions", "one graph"])
def test_a_server_pinned_to_a_graph_tells_of_that_graph_after_newer_ones_are_built(tmp_path: Path, layout: str) -> None:
    shop = Shop(tmp_path, FILES)
    shop.build()
    if layout == "one graph":  # as builds left it before they published revisions
        folder = resolve_graph(shop.db).parent
        for path in folder.iterdir():
            path.rename(shop.db.parent / path.name)
        (shop.db.parent / CURRENT_FILE).unlink()
    adapter = KuzuAdapter(resolve_graph(shop.db))
    adapter.init_db(read_only=True)
    server = create_mcp_server(shop.db, repo_path=shop.repo, adapter=adapter)
    for behind in range(1, DEFAULT_KEEP + 2):  # the last build removes the first graph's folder
        shop.append("shop/other.py")
        shop.commit()
        shop.build()
        assert f"{behind} commit" in last_line(server, "callers", symbol="total")
        assert f"Commits behind HEAD:** {behind}" in resource(server)
    assert "behind HEAD" not in last_line(create_mcp_server(shop.db, repo_path=shop.repo), "callers", symbol="total")


def test_a_shallow_clone_that_lacks_commits_between_does_not_count_them(tmp_path: Path) -> None:
    shop, clone = Shop(tmp_path, FILES), tmp_path / "clone"
    shop.build()
    _git(tmp_path, "clone", "-q", "--depth", "1", shop.repo.as_uri(), str(clone))
    for _ in range(4):
        shop.append("shop/other.py")
        shop.commit()
    _git(clone, "fetch", "-q", "--depth", "1")
    _git(clone, "reset", "-q", "--hard", "FETCH_HEAD")
    server = create_mcp_server(shop.db, repo_path=clone)
    assert "built at" in last_line(server, "callers", symbol="total") and "Commits behind HEAD:** unknown" in resource(server)
    _git(clone, "fetch", "-q", "--unshallow")
    assert "4 commits behind HEAD" in last_line(server, "callers", symbol="total")


def test_a_shallow_clone_with_a_merge_does_not_count(tmp_path: Path) -> None:
    """It can hold one way back to the commit of the build and lack the commits of the other."""
    shop, clone = Shop(tmp_path, FILES), tmp_path / "clone"
    shop.build()
    _git(shop.repo, "checkout", "-q", "-b", "side")
    for _ in range(5):
        shop.append("shop/other.py")
        shop.commit()
    _git(shop.repo, "checkout", "-q", "-")
    _git(shop.repo, "merge", "-q", "--no-ff", "-m", "merge", "side")
    for depth in ("2", "3"):
        _git(tmp_path, "clone", "-q", "--depth", depth, shop.repo.as_uri(), f"{clone}{depth}")
        server = create_mcp_server(shop.db, repo_path=Path(f"{clone}{depth}"))
        assert "built at" in last_line(server, "callers", symbol="total") and "HEAD:** unknown" in resource(server)
    assert "6 commits behind HEAD" in last_line(create_mcp_server(shop.db, repo_path=shop.repo), "callers", symbol="total")


def test_a_frontend_is_compared_with_the_commit_it_was_built_at(tmp_path: Path) -> None:
    shop, web = Shop(tmp_path, FILES), committed_repo(tmp_path / "web", WEB)
    shop.build("--frontend", str(web))
    for repo in (shop.repo, web):
        assert "HEAD" not in last_line(create_mcp_server(shop.db, repo_path=repo), "callers", symbol="total")
    _git(tmp_path, "clone", "-q", str(web), str(tmp_path / "copy"))
    for repo in (tmp_path / "copy", web / "src"):
        assert "HEAD" not in last_line(create_mcp_server(shop.db, repo_path=repo), "callers", symbol="total")
    (web / "src/other.ts").write_text("export const more = 1;\n")
    _git(web, "commit", "-qam", "more")
    assert "1 commit behind HEAD" in last_line(create_mcp_server(shop.db, repo_path=web), "callers", symbol="total")


def test_the_line_is_in_the_text_and_in_the_data_of_an_answer(outrun: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    """Through a client's session, which also checks the data against the tool's own schema."""
    monkeypatch.setenv("CODE_INTEL_TOOLS", "all,advanced")

    async def ask() -> dict[str, CallToolResult]:
        async with create_connected_server_and_client_session(create_mcp_server(outrun.db, repo_path=outrun.repo)) as client:
            return {name: await client.call_tool(name, {"symbol": "total"}) for name in ("callers", "why")}

    answers = asyncio.run(ask())
    assert answers["callers"].structuredContent is None and answers["why"].structuredContent is not None
    for answer in answers.values():
        assert "1 commit behind HEAD" in str(answer.content[-1]) and not answer.isError
    assert "1 commit behind HEAD" in answers["why"].structuredContent["result"]


@pytest.mark.parametrize("command", ["callers", "where", "dead", "pack", "why"])
def test_a_graph_given_from_elsewhere_is_compared_with_its_own_repository(
    outrun: Shop, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    committed_repo(tmp_path / "elsewhere", {"README.md": "x\n"})
    monkeypatch.chdir(tmp_path / "elsewhere")
    run = CliRunner().invoke(cli, [command, *([] if command == "dead" else ["total"]), "--db", str(outrun.db)])
    assert run.exit_code == 0 and run.output.count("1 commit behind HEAD") == 1, run.output


@pytest.fixture(scope="module")
def outrun(tmp_path_factory: pytest.TempPathFactory) -> Shop:
    return _outrun(tmp_path_factory.mktemp("outrun"))


def _outrun(folder: Path) -> Shop:
    """A graph with a commit after it that adds the function ``newer``."""
    shop = Shop(folder, FILES)
    shop.build()
    shop.append("shop/other.py", "\n\ndef newer():\n    return 1\n")
    shop.commit()
    return shop


ASKED = [
    ("callers",),
    ("impact",),
    ("sites",),
    ("pack",),
    ("where",),
    ("trace", "checkout"),
    ("span",),
    ("why",),
    ("tests-for",),
    ("changes",),
]


@pytest.mark.parametrize("command", ASKED, ids=lambda command: command[0])
def test_a_command_that_does_not_find_a_newer_symbol_says_the_graph_is_behind(outrun: Shop, command: tuple[str, ...]) -> None:
    run = CliRunner().invoke(cli, [*command, "newer", "--db", str(outrun.db), "--repo", str(outrun.repo)])
    assert run.output.count("1 commit behind HEAD") == 1, run.output
    assert (run.exit_code != 0) is (command != ("tests-for",)), run.output  # that one names the symbol it did not find


def test_overview_reads_the_repository_the_build_recorded(outrun: Shop) -> None:
    run = CliRunner().invoke(cli, ["overview", "newer", "--db", str(outrun.db)])
    assert run.exit_code != 0 and "1 commit behind HEAD" in run.output


@pytest.mark.parametrize("name", ["total", "newer"], ids=["an answer", "a name that is not found"])
@pytest.mark.parametrize("command", [*(c for c in ASKED if c != ("pack",)), ("dead",), ("diff-impact",)], ids=lambda command: command[0])
def test_an_answer_as_json_holds_the_line_as_data(outrun: Shop, command: tuple[str, ...], name: str) -> None:
    asked = [name] if command[0] not in ("dead", "diff-impact") else []
    run = CliRunner().invoke(cli, [*command, *asked, "--json", "--db", str(outrun.db), "--repo", str(outrun.repo)])
    assert "1 commit behind HEAD" in json.loads(run.stdout)["staleness"]


def test_each_of_several_repositories_is_compared_with_its_own_commit(tmp_path: Path) -> None:
    """The folder with the configuration can be a repository of its own."""
    home = tmp_path / "home"
    committed_repo(home, {".code-intel.toml": '[[repos]]\nname = "api"\npath = "../api"\n\n[[repos]]\nname = "web"\npath = "../web"\n'})
    api, web = committed_repo(tmp_path / "api", FILES), committed_repo(tmp_path / "web", WEB)
    db = home / ".code-intel" / "graph.db"
    built = CliRunner().invoke(cli, ["build", "--repo", str(home), "--db", str(db)])
    assert built.exit_code == 0, built.output
    server = create_mcp_server(db, repo_path=home)
    assert "HEAD" not in last_line(server, "callers", symbol="apart")
    (web / "src/other.ts").write_text("export const more = 1;\n")
    _git(web, "commit", "-qam", "more")
    assert "(web: it is 1 commit behind HEAD)" in last_line(server, "callers", symbol="apart")
    assert f"## {web}" in resource(server) and f"## {api}" in resource(server) and "- src/other.ts" in resource(server)
    manifest = graph_dir(db) / "manifest.json"  # as an older build left it, with the commit of one of them
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "repo_commits": {}}))
    assert "HEAD" not in last_line(create_mcp_server(db, repo_path=home), "callers", symbol="apart")


def test_an_answer_does_not_wait_for_a_git_that_hangs(outrun: Shop, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    server = create_mcp_server(outrun.db, repo_path=outrun.repo)
    assert "1 commit behind HEAD" in last_line(server, "callers", symbol="total")
    (tmp_path / "git").write_text("#!/bin/sh\nexec sleep 30\n")
    (tmp_path / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setattr(staleness, "WAIT", 0.2)
    started = time.monotonic()
    assert "HEAD" not in last_line(server, "callers", symbol="total") and time.monotonic() - started < 10


@pytest.mark.parametrize("branch", ["with a commit", "without one"])
def test_all_that_git_is_asked_for_one_answer_shares_one_deadline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, branch: str) -> None:
    """Each call answers in time, all of them together do not."""
    shop = _outrun(tmp_path)
    if branch == "without one":
        subprocess.run(["git", "checkout", "-q", "--orphan", "fresh"], cwd=shop.repo, check=True)
    server = create_mcp_server(shop.db, repo_path=shop.repo)
    (tmp_path / "git").write_text(f'#!/bin/sh\nsleep 0.6\nexec {shutil.which("git")} "$@"\n')
    (tmp_path / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    monkeypatch.setattr(staleness, "WAIT", 1.0)
    assert "HEAD" not in last_line(server, "callers", symbol="total")
    monkeypatch.setattr(staleness, "WAIT", 30.0)
    assert "HEAD" in last_line(server, "callers", symbol="total")


def test_a_command_shares_the_deadline_too(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """With a frontend git is asked three times: for the commit of the build, for HEAD, and for the commits between. The
    last two alone are in time."""
    shop, web = Shop(tmp_path, FILES), committed_repo(tmp_path / "web", WEB)
    shop.build("--frontend", str(web))
    shop.append("shop/other.py")
    shop.commit()
    (tmp_path / "git").write_text(f'#!/bin/sh\nsleep 0.6\nexec {shutil.which("git")} "$@"\n')
    (tmp_path / "git").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
    for wait, told in ((1.5, False), (30.0, True)):
        monkeypatch.setattr(staleness, "WAIT", wait)
        run = CliRunner().invoke(cli, ["where", "total", "--db", str(shop.db), "--repo", str(shop.repo)])
        assert run.exit_code == 0 and ("1 commit behind HEAD" in run.output) is told, run.output


def test_an_answer_does_not_wait_for_a_free_thread(outrun: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    server = create_mcp_server(outrun.db, repo_path=outrun.repo)
    monkeypatch.setattr(staleness, "WAIT", 0.2)
    free = threading.Event()

    async def ask() -> bool:
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(1))
        held = loop.run_in_executor(None, free.wait, 30)
        try:
            await asyncio.wait_for(server.call_tool("callers", {"symbol": "total"}), 10)
            return not held.done()
        finally:
            free.set()

    assert asyncio.run(ask())


def test_every_tool_says_so_when_it_does_not_find_a_newer_symbol(outrun: Shop, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CODE_INTEL_TOOLS", "all,advanced")
    server = create_mcp_server(outrun.db, repo_path=outrun.repo)
    tools = {tool.name: tool.inputSchema.get("required", []) for tool in asyncio.run(server.list_tools())}
    assert {"callers", "context", "impact", "trace", "why"} <= tools.keys()
    silent = [
        tool for tool, needs in tools.items() if "1 commit behind HEAD" not in last_line(server, tool, **dict.fromkeys(needs, "newer"))
    ]
    assert not silent
