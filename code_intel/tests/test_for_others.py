"""What a command hands on to others says nothing of an edit that the user hides from git (code_intel/for_others.py): a page, the report of
a pull request, a question to a model, comments and texts that are uploaded, and the answers that another machine gets. All of them take
git's version of such a file, and tell the same as before where nothing is hidden."""

from __future__ import annotations

import asyncio
import itertools
import json
import re
import shutil
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP

from code_intel import cli, for_others
from code_intel.db import GraphStore
from code_intel.explorer import app as explorer
from code_intel.explorer import command
from code_intel.freshness.ask import UpdateFailed
from code_intel.graph_diff import load_graph
from code_intel.intent import pr_enricher
from code_intel.intent.store import IntentStore
from code_intel.mcp.tools import synthesize
from code_intel.synthesis import commands
from code_intel.synthesis.module_docs import SUMMARY_NOTE
from code_intel.synthesis.prompts import format_context_for_llm
from code_intel.synthesis.synthesizer import SynthesisResult
from pipeline.file_state import MISSING
from pipeline.fingerprint import BuildManifest
from search import embeddings

CART = '"""Carts."""\n\n\ndef total(items{}):\n    """The sum."""\n    return sum(items)\n'
LOGIN = (
    '"""{0}Login."""\nfrom shop.cart import total\n\n\ndef start(key="{0}none"):\n    """{0}Begins."""\n'
    "    # NOTE: {0}the login begins here, see the guide for it\n    return total([1], key)\n"
)
MINE = (
    LOGIN.format("MINE ")
    + '\n\ndef MINE_only():\n    """MINE, too."""\n    # NOTE: MINE, the password that the test server wants\n    return total([2])\n'
)
FLAGS = ["--skip-worktree", "--assume-unchanged"]
IN_NO_COMMIT, OF_ANOTHER_PROJECT = "0" * 40, "1" * 40  # as `git blame` says it of a line that is only on the disk; one that is not here


class _Index:
    """Pinecone's, which all projects share: with a comment from an earlier upload of the hidden edit, from before a line of the file moved,
    and two of another project, one in a file by the same path. *more*: what else is in it, by its id: the text and the commit."""

    OF_ANOTHER: ClassVar[dict[str, str]] = {
        "comment:other/app.py:1": "of another project",
        "comment:shop/login.py:77": "of another project, too",
    }

    def __init__(self, more: dict[str, tuple[str, str]] | None = None) -> None:
        mine = {"comment:shop/login.py:99": ("In MINE_only: NOTE: MINE, the password that the test server wants", IN_NO_COMMIT)}
        said = {i: (text, OF_ANOTHER_PROJECT) for i, text in self.OF_ANOTHER.items()} | mine | (more or {})
        self.held: dict[str, dict[str, Any]] = {i: {"content": text, "commit_sha": commit} for i, (text, commit) in said.items()}

    def list(self, *, namespace: str, prefix: str) -> Iterator[list[str]]:
        yield [i for i in self.held if i.startswith(prefix)]

    def fetch(self, *, ids: list[str], namespace: str) -> SimpleNamespace:
        return SimpleNamespace(vectors={i: SimpleNamespace(metadata=self.held[i]) for i in ids})

    def delete(self, *, ids: list[str], namespace: str) -> None:
        for i in ids:
            del self.held[i]

    def upsert_records(self, _namespace: str, records: list[dict[str, Any]]) -> None:
        self.held |= {r["_id"]: r for r in records}


@pytest.fixture
def shop(git_repo, monkeypatch):
    """A shop whose login calls the total that the last commit changed."""
    monkeypatch.setenv("CODE_INTEL_EMBED_MODEL", "off")
    for key in for_others.UPLOAD_KEYS:
        monkeypatch.delenv(key, raising=False)
    repo = git_repo("shop")
    repo.write("shop/__init__.py", '"""The shop."""\n')
    repo.write("shop/cart.py", CART.format(", key=None"))
    repo.write("shop/login.py", LOGIN.format(""))
    repo.write("shop/app.py", "from shop.login import start\n\n\ndef begin():\n    return start()\n")
    repo.commit("start")
    repo.write("shop/cart.py", CART.format(""))
    repo.commit("the total takes no key")
    monkeypatch.chdir(repo.path)
    return repo


def _hide(repo, flag: str | None) -> None:
    if flag is not None:
        repo.git("update-index", flag, "shop/login.py")
    repo.write("shop/login.py", MINE)


def _run(*args: str) -> str:
    done = CliRunner().invoke(cli.cli, list(args))
    assert done.exit_code == 0, (args, done.output, done.exception)
    return done.output


def _docs(repo, _monkeypatch, build: bool = True) -> str:
    if build:
        _run("build")
    out = _run("docs", "--out", "pages")
    pages = repo.path / "pages"
    return out + "".join(p.read_text() for p in sorted(pages.rglob("*")) if p.is_file())


def _pr(repo, _monkeypatch) -> str:
    _run("build")
    out = _run("pr", "--base", "HEAD~1", "--output", "report.md")
    return out + (repo.path / "report.md").read_text()


def _synthesize(_repo, monkeypatch) -> str:
    asked: list[str] = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up")
    monkeypatch.setattr(commands, "has_extra", lambda _name: True)

    def ask(ctx, _model) -> SynthesisResult:
        asked.append(format_context_for_llm(ctx))
        return SynthesisResult("Totals", "# Totals\n\nWhat the model says.\n", "small", 1, 1, "stand-in", False)

    monkeypatch.setattr(commands, "synthesize_feature", ask)
    _run("build")
    _run("synthesize", "HEAD~1..HEAD")
    return asked[0]


def _enriched(monkeypatch, index: _Index) -> None:
    monkeypatch.setenv("PINECONE_API_KEY", "made-up")
    monkeypatch.setattr(IntentStore, "__init__", lambda self, **_kw: setattr(self, "_index", index))
    monkeypatch.setattr(pr_enricher, "enrich_with_pr_data", lambda *_a: 0)
    _run("build", "--enrich")


def _comments(_repo, monkeypatch) -> str:
    index = _Index()
    _enriched(monkeypatch, index)
    assert {i: index.held[i]["content"] for i in index.OF_ANOTHER} == index.OF_ANOTHER
    return "".join(f"{i} {record}\n" for i, record in index.held.items() if i not in index.OF_ANOTHER)


def _texts(*builds: list[str]):
    def ran(repo, monkeypatch) -> str:
        sent: list[dict[str, str]] = []
        monkeypatch.setenv("GCP_CREDENTIALS_JSON", "made-up")

        class Index:
            def __init__(self, texts: dict[str, str], cache_dir: Path) -> None:
                sent.append(texts)

            def save(self, _to: Path) -> None: ...

        monkeypatch.setattr(embeddings, "build_embedding_index", Index)
        for build in builds:
            sent.clear()
            _run("build", *build)
            repo.write("shop/more.py", "def more(): ...\n")  # so that the next one has something to do
        return json.dumps(sent)

    return ran


TOOLS = (
    ("search", {"query": "start"}),
    ("context", {"symbol_id": "shop/login.py:start:Function"}),
    ("impact", {"symbol_id": "shop/cart.py:total:Function"}),
)


def _tool(_repo, monkeypatch) -> str:
    """The same question to a model, asked by an agent through the server's tool."""
    asked: list[str] = []
    monkeypatch.setenv("ANTHROPIC_API_KEY", "made-up")

    def ask(ctx, _model) -> SynthesisResult:
        asked.append(format_context_for_llm(ctx))
        return SynthesisResult("Totals", "# Totals\n\nWhat the model says.\n", "small", 1, 1, "stand-in", False)

    monkeypatch.setattr(synthesize, "synthesize_feature", ask)
    _run("build")
    server = FastMCP("server")
    with GraphStore(".code-intel/graph.db") as stored:
        stored.init_db(read_only=True)
        synthesize.register_synthesize_tool(server, stored)
        asyncio.run(server.call_tool("synthesize_feature_tool", {"scope": "HEAD~1..HEAD"}))
    return asked[0]


def _servers(monkeypatch) -> list[FastMCP]:
    """Every server that is made from here on."""
    servers: list[FastMCP] = []
    made = explorer.create_mcp_server
    monkeypatch.setattr(explorer, "create_mcp_server", lambda *a, **k: servers.append(made(*a, **k)) or servers[-1])
    return servers


def _served(*args: str):
    def ran(_repo, monkeypatch) -> str:
        said: list[str] = []
        servers = _servers(monkeypatch)

        def asks(app, **_kw) -> None:
            with TestClient(app, base_url="http://localhost") as other:
                for tool, given in TOOLS:
                    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": given}}
                    said.append(other.post("/api/mcp", json=call).text)
                    assert "Unknown tool" not in said[-1]  # it tells of nothing, so of nothing hidden either
            # both show code, and read it from the file itself
            for tool, given in (("impact", {"symbol": "begin", "direction": "callees"}), ("context", {"symbol": "start"})):
                said.append(str(asyncio.run(servers[0].call_tool(tool, given))))

        monkeypatch.setattr(command.uvicorn, "run", asks)
        _run("build")
        _run("serve", *args)
        return "\n".join(said)

    return ran


#: A way to others -> what gives all that goes there.
WAYS = {
    "docs": _docs,
    "pr": _pr,
    "synthesize": _synthesize,
    "synthesize, by the server's tool": _tool,
    "comments to Pinecone": _comments,
    "texts to Google": _texts([]),
    "texts to Google, of an update": _texts([], ["--incremental"]),
    "serve, a wide address": _served("--host", "0.0.0.0"),
    "serve, through a tunnel": _served("--allowed-host", "shop.example.com"),
}


@pytest.mark.parametrize("flag", FLAGS)
@pytest.mark.parametrize("way", WAYS)
def test_what_goes_to_others_says_nothing_of_a_hidden_edit(shop, monkeypatch, way, flag):
    _hide(shop, flag)
    before = shop.git("status", "--porcelain")
    out = WAYS[way](shop, monkeypatch)
    assert "MINE" not in out
    assert re.search(r"start|Begins|the login begins here", out), out[:2000]  # git's version of the file is told of
    assert not way.startswith("serve") or ('def start(key="none"):' in out and "return total([1], key)" in out)
    assert (shop.path / "shop/login.py").read_text() == MINE
    assert shop.git("worktree", "list").count("\n") <= 1 and shop.git("status", "--porcelain").startswith(before)


@pytest.mark.parametrize("way", WAYS)
def test_where_nothing_is_hidden_the_edit_is_told_and_no_second_graph_is_made(shop, monkeypatch, way):
    _hide(shop, None)
    monkeypatch.setattr(for_others, "_Second", None)
    assert "MINE" in WAYS[way](shop, monkeypatch)


def test_comments_are_taken_back_file_by_file_and_of_this_project_alone(shop, monkeypatch):
    """Two files have a hidden edit. What the one says is no word on the other, neither on what goes nor on what git holds."""
    catalog, price = "NOTE: generated from the shared catalog, do not edit", "NOTE: the price is rounded here, as the shop wants"
    shop.write("shop/cart.py", f"{CART.format('')}\n\n# {price}\nROUNDED = 2\n")
    shop.commit("a price is rounded")
    here = shop.head()
    for name in ("cart", "login"):
        shop.git("update-index", FLAGS[0], f"shop/{name}.py")
    shop.write("shop/cart.py", (shop.path / "shop/cart.py").read_text() + "\n# NOTE: how many are in the cart at most\nMOST = 9\n")
    shop.write("shop/login.py", f"{LOGIN.format('')}\n\n# {catalog}\nCATALOG = 1\n\n# {price}\nROUNDED = 3\n")
    goes = {
        "comment:shop/login.py:90": (catalog, IN_NO_COMMIT),
        "comment:shop/login.py:91": (catalog, here),  # its first line is in a commit, a later one is not
        "comment:shop/login.py:92": (price, IN_NO_COMMIT),  # git's version of the other file says it
    }
    stays = {
        "comment:shop/login.py:77": (catalog, OF_ANOTHER_PROJECT),
        "comment:shop/cart.py:77": (catalog, OF_ANOTHER_PROJECT),
        "comment:shop/cart.py:78": (catalog, IN_NO_COMMIT),
    }
    index = _Index(goes | stays)
    _enriched(monkeypatch, index)
    assert {i: i in index.held for i in goes | stays} == dict.fromkeys(goes, False) | dict.fromkeys(stays, True)
    assert price in {record["content"] for i, record in index.held.items() if i.startswith("comment:shop/cart.py:")}


SUMMARY = f"<!-- summary:start -->\n{SUMMARY_NOTE}\n\nMINE, as a model once wrote.\n<!-- summary:end -->\n\n"


def test_an_old_summary_of_a_hidden_edit_goes_and_another_stays(shop, monkeypatch):
    shop.write("other/__init__.py", '"""Another."""\n\n\ndef another(): ...\n')
    shop.commit("another module")
    _docs(shop, monkeypatch)
    pages = [shop.path / f"pages/modules/{name}.md" for name in ("shop", "other")]
    for page in pages:
        title, _, rest = page.read_text().partition("\n\n")
        page.write_text(f"{title}\n\n{SUMMARY}{rest}")
    _hide(shop, FLAGS[0])
    _docs(shop, monkeypatch)
    assert ["as a model once wrote" in page.read_text() for page in pages] == [False, True]


@pytest.mark.parametrize("where", ["no repository", "a repository of another user", "no git"])
def test_a_server_for_others_starts_where_git_says_nothing(shop, monkeypatch, tmp_path, where):
    _run("build")
    if where == "no repository":  # the graph alone, copied to where it is served
        shutil.copytree(shop.path / ".code-intel", tmp_path / "served" / ".code-intel")
        shutil.rmtree(shop.path)
        monkeypatch.chdir(tmp_path / "served")
    elif where == "no git":
        monkeypatch.setattr(for_others.shutil, "which", lambda _name: None)
    else:
        monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    served: list[object] = []
    monkeypatch.setattr(command.uvicorn, "run", lambda app, **_kw: served.append(app))
    _run("serve", "--host", "0.0.0.0")
    assert served


def test_a_hidden_edit_in_a_repository_that_git_does_not_read_is_not_served(shop, monkeypatch):
    _hide(shop, FLAGS[0])
    _run("build")
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    monkeypatch.setattr(command.uvicorn, "run", lambda *_a, **_kw: pytest.fail("it is served"))
    done = CliRunner().invoke(cli.cli, ["serve", "--host", "0.0.0.0"])
    assert done.exit_code == 1 and "hide from git" in done.output and "safe.directory" in done.output


@pytest.mark.parametrize("where", ["beside each other", "by their full path"])
def test_several_repositories_of_which_one_has_a_hidden_edit(shop, monkeypatch, tmp_path, where):
    for name in ("api", "lib"):
        (tmp_path / name).mkdir()
        repo = type(shop)(tmp_path / name)
        repo.write("shop/__init__.py", "")
        repo.write("shop/cart.py", CART.format(""))
        repo.write("shop/login.py", LOGIN.format(""))
        repo.commit("start")
        _hide(repo, FLAGS[0] if name == "lib" else None)
    api = type(shop)(tmp_path / "api")
    api.write("shop/login.py", LOGIN.format(""))
    at = {name: name if where == "beside each other" else str(tmp_path / name) for name in ("api", "lib")}
    (tmp_path / ".code-intel.toml").write_text("".join(f'[[repos]]\nname = "{n}"\npath = "{p}"\n\n' for n, p in at.items()))
    monkeypatch.chdir(tmp_path)
    sent = _texts([])(shop, monkeypatch)
    assert "MINE" not in sent and "api/shop/login.py" in sent and "lib/shop/login.py" in sent


@pytest.mark.parametrize("built", ["of several repositories", "with a frontend"])
def test_a_temp_folder_behind_a_link_is_no_other_folder(shop, monkeypatch, tmp_path, built):
    """As a Mac's is: ``/var/folders``, where ``/var`` is a link."""
    shop.write("web/page.ts", "export const page = 1\n")
    if built == "of several repositories":
        shop.write(".code-intel.toml", "".join(f'[[repos]]\nname = "{name}"\npath = "{name}"\n\n' for name in ("shop", "web")))
    shop.commit("a page")
    shop.write("shop/cart.py", CART.format(", key=None"))
    shop.commit("the total takes a key again")
    _hide(shop, FLAGS[0])
    _run("build", *(["--frontend", "web"] if built == "with a frontend" else []))
    real, link = tmp_path / "temp", tmp_path / "linked"
    real.mkdir()
    link.symlink_to(real)
    reports = []
    for temp in (real, link):
        monkeypatch.setenv("TMPDIR", str(temp))
        monkeypatch.setattr(tempfile, "tempdir", None)  # it is asked once and kept
        _run("pr", "--base", "HEAD~1", "--no-checks", "--output", "report.md")
        reports.append(re.sub(r"\d+ ms", "", (shop.path / "report.md").read_text()))
    assert reports[0] == reports[1] and "total" in reports[1] and "MINE" not in reports[1]
    assert list(real.iterdir()) == []


def test_a_repository_that_would_be_read_as_it_stands_is_not_handed_on(shop, tmp_path):
    """The settings spell its full path in another way, so the second folder's settings lead to it still."""
    (tmp_path / "lib").mkdir()
    lib = type(shop)(tmp_path / "lib")
    lib.write("price.py", "def price():\n    return 1\n")
    lib.commit("start")
    spelled = f"{lib.path.parent}/\\u006cib"
    shop.write(".code-intel.toml", f'[[repos]]\nname = "shop"\npath = "shop"\n\n[[repos]]\nname = "lib"\npath = "{spelled}"\n')
    shop.commit("the other one")
    _hide(shop, FLAGS[0])
    _run("build")
    done = CliRunner().invoke(cli.cli, ["pr", "--base", "HEAD~1", "--no-checks"])
    assert done.exit_code == 1 and f"nothing is handed on: {lib.path.resolve()} would be read as it stands" in done.output


def test_the_second_graph_leaves_out_what_the_stored_one_does(shop, monkeypatch):
    _hide(shop, FLAGS[0])
    shop.write("vendored/left_out.py", "def left_out(): ...\n")
    shop.commit("vendored")
    _run("build", "--exclude", "vendored/")
    _run("docs", "--out", "pages")
    said = "".join(p.read_text() for p in (shop.path / "pages").rglob("*.md"))
    assert "Login." in said and "MINE" not in said and "left_out" not in said
    (for_others.graph_dir(shop.path / ".code-intel/graph.db") / "build_options.json").unlink()  # as an older build left it
    _run("docs", "--out", "again")
    said = "".join(p.read_text() for p in (shop.path / "again").rglob("*.md"))
    assert "Login." in said and "MINE" not in said and "left_out" not in said


_NAMES = ("sql", {"query": "SELECT name, docstring FROM CodeNode"})


def _answers(monkeypatch, *steps, ask=_NAMES, given=()) -> list[str]:
    """What a server for other machines says of all names and docstrings (or to *ask*), after each of the *steps*."""
    said: list[str] = []
    servers = _servers(monkeypatch)

    def asks(app, **_kw) -> None:
        with TestClient(app, base_url="http://localhost"):
            for step in steps:
                step()
                try:
                    said.append(str(asyncio.run(servers[0].call_tool(*ask))))
                except UpdateFailed as why:
                    said.append(str(why))

    monkeypatch.setattr(command.uvicorn, "run", asks)
    _run("serve", "--host", "0.0.0.0", *given)
    return said


def test_a_server_for_others_answers_from_the_code_as_it_is_but_for_what_is_hidden(shop, monkeypatch):
    _hide(shop, FLAGS[0])
    _run("build")
    before, open_one, hidden_one, back = _answers(
        monkeypatch,
        lambda: None,
        lambda: shop.write("shop/later.py", 'def added_later():\n    """Made while the server runs."""\n'),
        lambda: shop.write("shop/login.py", MINE + '\n\ndef mine_too():\n    """MINE, too."""\n'),
        lambda: (shop.git("update-index", "--no-skip-worktree", "shop/login.py"), shop.git("checkout", "shop/login.py")),
    )
    assert "Begins." in before and "added_later" not in before
    assert "added_later" in open_one and "added_later" in hidden_one and "mine_too" not in hidden_one
    assert "added_later" in back and not any("MINE" in said for said in (before, open_one, hidden_one, back))


def test_a_server_for_others_sees_an_edit_of_a_file_that_no_graph_holds(shop, monkeypatch):
    _hide(shop, FLAGS[0])
    _run("build")
    before, after = _answers(
        monkeypatch, lambda: None, lambda: shop.write("guide.html", "<p>See total</p>\n"), ask=("callers", {"symbol": "total"})
    )
    assert "guide.html" not in before and "guide.html: 1" in after and "MINE" not in after


@pytest.mark.parametrize("ask", [_NAMES, ("search", {"query": "vendored secret"})], ids=["names", "search"])
def test_a_server_for_others_leaves_out_what_its_graph_does_however_often_that_is_updated(shop, monkeypatch, ask):
    """Builds beside it delete the graph that it began with: the last three stay."""
    _hide(shop, FLAGS[0])
    shop.write("vendored/left_out.py", 'def left_out():\n    """The vendored secret."""\n')
    shop.commit("vendored")
    _run("build", "--exclude", "vendored/")

    texts = itertools.count()  # each a new one: of an old one the kept graph is taken again

    def update_twice() -> None:
        for n in itertools.islice(texts, 2):
            shop.write("shop/later.py", f'def later{n}():\n    """No vendored secret."""\n    return {n}\n')
            _run("build", "--incremental", "--exclude", "vendored/")

    all_said = _answers(monkeypatch, lambda: None, update_twice, update_twice, ask=ask)
    assert not any("left_out" in said or "MINE" in said for said in all_said) and "later1" in all_said[1] and "later3" in all_said[2]


@pytest.mark.parametrize(
    ("when", "hidden"),
    [
        ("named by its path", True),
        ("between its path and its options", True),
        ("with all others", True),
        ("with all others", False),
        ("with its whole folder", False),
    ],
)
def test_a_server_for_others_makes_nothing_of_a_graph_that_is_gone(shop, monkeypatch, when, hidden):
    """Nor of a new one: that would know of no option, and have what this left out."""
    if hidden:
        _hide(shop, FLAGS[0])
    _run("build", "--exclude", "vendored/")
    first = for_others.resolve_graph(shop.path / ".code-intel/graph.db")

    def deleted(*args, **kwargs):
        shutil.rmtree(first.parent)
        return first

    def goes() -> None:
        if when == "named by its path":
            deleted()
        elif when == "with all others":
            for graph in first.parents[1].iterdir():
                shutil.rmtree(graph)
        elif when == "with its whole folder":
            shutil.rmtree(shop.path / ".code-intel")
        else:
            monkeypatch.setattr(for_others, "up_to_date", deleted)

    before, after = _answers(monkeypatch, lambda: None, goes, given=("--db", str(first)) if when == "named by its path" else ())
    assert "Begins." in before and "is not there any more" in after


def test_a_server_for_others_builds_a_graph_anew_that_left_nothing_out(shop, monkeypatch):
    _run("build")
    before, after = _answers(monkeypatch, lambda: None, lambda: shutil.rmtree(shop.path / ".code-intel"))
    assert "Begins." in before and after == before


def test_an_edit_that_is_hidden_while_a_question_is_worked_out_is_not_told(shop, monkeypatch):
    _run("build")
    update = for_others.up_to_date

    def slow(*args, **kwargs):
        _hide(shop, FLAGS[0])
        return update(*args, **kwargs)

    (said,) = _answers(monkeypatch, lambda: monkeypatch.setattr(for_others, "up_to_date", slow))
    assert "hidden from git since this server began" in said and "MINE" not in said


@pytest.mark.parametrize(("flags", "told"), [([FLAGS[1]], "Begins."), ([FLAGS[1], "--no-assume-unchanged"], "changed again and again")])
def test_an_edit_that_is_hidden_while_the_second_graph_is_made_is_not_told(shop, monkeypatch, flags, told):
    _hide(shop, FLAGS[0])
    _run("build")
    build, turns = for_others._Second._build, itertools.cycle(flags)

    def slow(self, asked):
        build(self, asked)
        shop.git("update-index", next(turns), "shop/app.py")

    def edited():
        shop.write("shop/app.py", 'from shop.login import start\n\n\ndef begin():\n    """SECRET"""\n    return start()\n')
        monkeypatch.setattr(for_others._Second, "_build", slow)

    before, after = _answers(monkeypatch, lambda: None, edited)
    assert "Begins." in before and "SECRET" not in after and told in after


def test_a_file_in_the_middle_of_an_edit_is_told_to_others_as_it_was(shop, monkeypatch):
    _hide(shop, FLAGS[0])
    _run("build")
    shop.write("shop/cart.py", CART.format("") + "\n\ndef half(\n")
    (amid,) = _answers(monkeypatch, lambda: None)
    assert "The sum." in amid and "Begins." in amid and "MINE" not in amid


def test_nor_is_told_whom_a_hidden_edit_names_in_a_file_that_cannot_be_read(shop):
    """A build takes the names in such a file for uses: here, for the user alone, the only one of ``begin``."""
    old = "import asyncio\n\n\ndef go(loop):\n    return asyncio.async(loop)\n"
    shop.write("shop/old.py", old)
    shop.commit("for an older Python")
    shop.git("update-index", FLAGS[0], "shop/old.py")
    shop.write("shop/old.py", old + "\n\ndef more():\n    from shop.app import begin\n\n    return begin()\n")
    _run("build")
    db = shop.path / ".code-intel/graph.db"

    def said(graph: Path) -> str:
        return str(next(node.metadata for node in load_graph(graph).iter_nodes() if node.name == "begin"))

    with for_others.for_others(shop.path, db, "it is tried") as handed:
        assert "shop/old.py" in said(db) and "shop/old.py" not in said(handed.db)


def _in_the_middle_of_taking_it_out(repo, flag: str) -> None:
    """git sees the file again, and the password is gone from it, but a line is half written."""
    repo.git("update-index", flag.replace("--", "--no-"), "shop/login.py")
    repo.write("shop/login.py", LOGIN.format("") + "\n\ndef half(\n")


@pytest.mark.parametrize("flag", FLAGS)
@pytest.mark.parametrize("way", ["docs", "docs, with another hidden edit", "a server from then on", "a server that ran before"])
def test_what_was_read_while_it_was_hidden_is_not_told_later(shop, monkeypatch, way, flag):
    _run("build")
    _hide(shop, flag)
    _run("build", "--incremental")
    if way == "a server that ran before":
        said = _answers(monkeypatch, lambda: None, lambda: _in_the_middle_of_taking_it_out(shop, flag))
    else:
        _in_the_middle_of_taking_it_out(shop, flag)
        if way == "docs, with another hidden edit":
            shop.git("update-index", flag, "shop/app.py")
            shop.write("shop/app.py", "from shop.login import start\n\n\ndef begin():\n    return start(2)\n")
        said = _answers(monkeypatch, lambda: None) if way == "a server from then on" else [_docs(shop, monkeypatch, build=False)]
    assert all("Begins." in each and "MINE" not in each for each in said)


#: Of a project in Rust, whose update no question waits for.
CARGO = '[package]\nname = "till"\nversion = "0.1.0"\nedition = "2021"\n'


@pytest.mark.parametrize("flag", FLAGS)
def test_a_hidden_edit_of_the_settings_that_an_update_took_in_is_not_told_later(shop, monkeypatch, flag):
    """Git sees the file again, and a question waits for no build here: the project has Rust, too."""
    settings = '[project]\nname = "shop"\nversion = "1"\n\n[project.scripts]\nshop = "shop.app:begin"\n'
    shop.write("pyproject.toml", settings)
    shop.write("Cargo.toml", CARGO)
    shop.write("src/lib.rs", "pub fn open() -> u32 {\n    1\n}\n")
    shop.commit("settings, and a till in Rust")
    _run("build")
    shop.git("update-index", flag, "pyproject.toml")
    shop.write("pyproject.toml", settings + 'MINE = "shop.login:start"\n')
    _run("build", "--incremental")
    entry = next(n for n in load_graph(shop.path / ".code-intel").iter_nodes() if n.id == "shop/login.py:start:Function")
    assert "MINE" in str(entry.metadata)
    shop.git("update-index", flag.replace("--", "--no-"), "pyproject.toml")
    shop.git("checkout", "pyproject.toml")
    (said,) = _answers(monkeypatch, lambda: None, ask=("sql", {"query": "SELECT name, metadata FROM CodeNode"}))
    assert "begin" in said and "MINE" not in said


def test_a_hidden_edit_that_waits_for_the_next_build_is_not_told_either(shop, monkeypatch):
    """A question does not wait for the update of a Rust file, so the graph has it as it was."""
    shop.write("Cargo.toml", CARGO)
    shop.write("src/lib.rs", "/// Opens it.\npub fn open() -> u32 {\n    1\n}\n")
    shop.commit("a till")
    shop.git("update-index", FLAGS[0], "src/lib.rs")
    shop.write("src/lib.rs", "/// Opens it.\npub fn open() -> u32 {\n    1\n}\n\npub fn mine_MINE() -> u32 {\n    2\n}\n")
    _run("build")
    shop.git("update-index", "--no-skip-worktree", "src/lib.rs")
    shop.write("src/lib.rs", "/// Opens it.\npub fn open() -> u32 {\n    3\n}\n")
    (said,) = _answers(monkeypatch, lambda: None)
    assert '"Open' in said.replace("\\", "") and "MINE" not in said


def test_with_a_graph_from_before_nothing_is_called_hidden_where_nothing_is(shop):
    """It does not say which files were hidden when it was made, and it notes what a build looked for in vain: no text that anybody hid."""
    for folder in ("east", "west"):
        shop.write(f"{folder}/run.py", "def go():\n    pass\n")
        shop.write(f"{folder}/all.py", "from run import go\n\n\ndef every():\n    go()\n")
    shop.commit("two of one name")
    _run("build")
    beside = for_others.graph_dir(shop.path / ".code-intel/graph.db")
    manifest = BuildManifest.load(beside)
    assert manifest is not None and manifest.read_files is not None and MISSING in manifest.read_files.values()
    manifest.read_hidden = None
    manifest.save(beside)
    assert "hide from git" not in _run("docs", "--out", "pages")


@pytest.mark.parametrize("flag", FLAGS)
def test_an_edit_that_is_hidden_while_a_server_for_others_runs_stops_its_answers(shop, monkeypatch, flag):
    _run("build")
    before, quiet, after = _answers(monkeypatch, lambda: None, lambda: None, lambda: _hide(shop, flag))
    assert "Begins." in before and quiet == before  # nothing moved, so the graph is not compared with the files at the second question
    assert "hidden from git since this server began" in after and "MINE" not in after
