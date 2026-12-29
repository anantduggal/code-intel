"""Nobody builds here after the first graph: a question finds the code as it is by itself."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import json
import os
import pickle
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent

import code_intel
from code_intel.cli import cli
from code_intel.db import UnreadableDatabase
from code_intel.explorer import app
from code_intel.explorer.app import create_mcp_server, create_serve_app
from code_intel.freshness import ask, made_here, revisions
from code_intel.freshness.ask import ASKS, up_to_date
from code_intel.freshness.revisions import DEFAULT_KEEP, Revision, RevisionStore, graph_dir, resolve_graph
from code_intel.freshness.seen import NOTE
from code_intel.mcp.graph_state import FollowingFastMCP, GraphState
from code_intel.mcp.stdio_server import cli as stdio
from code_intel.tests.conftest import GitRepo as Repo
from code_intel.tests.differential import as_before_the_sums, as_it_was, build, load, load_search, stored_db_diff
from pipeline.checker import native_program
from pipeline.fingerprint import resolve_repo_root
from pipeline.languages import load_plugins
from pipeline.symbol_table import SymbolTable

SHOP = {
    "shop/cart.py": "from shop.tax import rate\n\n\ndef total(x):\n    return x + rate()\n",
    "shop/tax.py": "def rate():\n    return 1\n\n\ndef old_rate():\n    return 0\n",
    "shop/order.py": "from shop.cart import total\n\n\ndef order():\n    return total(2)\n",
    "web/cart.ts": "export function total() {\n  return 1\n}\n",
    "web/page.ts": "import { total } from './cart'\n\nexport function page() {\n  return total()\n}\n",
    ".github/workflows/ci.yml": "on: push\n",
}
GO = {
    "go.mod": "module example.com/shop\n\ngo 1.22\n",
    "cart.go": "package shop\n\nfunc Total() int { return 1 }\n\nfunc Order() int { return Total() }\n",
    "tax.go": "package shop\n\nfunc Tax() int { return Total() }\n",
}
#: A language whose update no question waits for.
NOT_QUICK = {
    "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
    "src/lib.rs": "pub fn total() -> u32 {\n    1\n}\n\npub fn order() -> u32 {\n    total()\n}\n",
}


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed_repo) -> Repo:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo = committed_repo("repo", ("shop", {**SHOP, ".gitignore": ".code-intel/\n"}))
    monkeypatch.chdir(repo.path)
    return repo


def _db(repo: Repo) -> Path:
    return repo.path / ".code-intel" / "graph.db"


def _callers(symbol: str, *extra: str, kind: str = "Function") -> set[str]:
    asked = CliRunner().invoke(cli, ["callers", f"{symbol}:{kind}", "--json", *extra], catch_exceptions=False)
    assert asked.exit_code == 0, asked.output
    return {row["name"] for row in json.loads(asked.stdout)["callers"]}


def _no_build(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object) -> None:
        raise AssertionError("nothing to build")

    monkeypatch.setattr("code_intel.cli._build_into", refuse)


def _git(repo: Repo, *command: str) -> None:
    subprocess.run(["git", *command], cwd=repo.path, check=True, capture_output=True)


def _new_caller(repo: Repo) -> None:
    repo.write("shop/gift.py", "from shop.cart import total\n\n\ndef gift():\n    return total(1)\n")


def _ignored(repo: Repo) -> None:
    repo.write(".gitignore", ".code-intel/\ngift.py\n")
    _new_caller(repo)


def _staged(repo: Repo) -> None:
    _new_caller(repo)
    _git(repo, "add", "-A")


def _committed(repo: Repo) -> None:
    _new_caller(repo)
    repo.commit("gift")


def _saved(repo: Repo) -> None:
    repo.write("shop/order.py", "from shop.cart import total\n\n\ndef order():\n    return 2\n\n\ndef quote():\n    return total(3)\n")


def _switched(repo: Repo) -> None:
    _git(repo, "checkout", "-q", "-b", "other")
    _committed(repo)


def _removed(repo: Repo) -> None:
    (repo.path / "shop/order.py").unlink()


def _renamed(repo: Repo) -> None:
    _git(repo, "mv", "shop/order.py", "shop/orders.py")


def _workflow(repo: Repo) -> None:
    repo.write(".github/workflows/ci.yml", "on: push\njobs: {}\n")


@pytest.mark.parametrize(
    ("change", "callers"),
    [
        (_saved, {"quote"}),
        (_new_caller, {"order", "gift"}),  # nobody has run git add
        (_ignored, {"order"}),
        (_staged, {"order", "gift"}),
        (_committed, {"order", "gift"}),
        (_switched, {"order", "gift"}),
        (_removed, set()),
        (_renamed, {"order"}),
        (_workflow, {"order"}),
    ],
)
def test_the_answer_is_that_of_a_fresh_build(repo: Repo, tmp_path: Path, change: Callable[[Repo], None], callers: set[str]) -> None:
    build(repo.path, _db(repo), incremental=False)
    assert _callers("shop/cart.py:total") == {"order"}
    change(repo)
    assert _callers("shop/cart.py:total") == callers
    fresh = tmp_path / "fresh" / "graph.db"
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(_db(repo), fresh)
    assert not any(load_search(_db(repo)).diff(load_search(fresh)).values())


@pytest.mark.parametrize(
    ("path", "old", "new", "symbol"),
    [
        ("shop/order.py", "def order", "def bill", "shop/cart.py:total"),
        ("web/page.ts", "function page", "function sheet", "web/cart.ts:total"),
    ],
)
def test_in_each_language(repo: Repo, path: str, old: str, new: str, symbol: str) -> None:
    build(repo.path, _db(repo), incremental=False)
    before = _callers(symbol)
    assert before == {old.split()[1]}
    repo.write(path, SHOP[path].replace(old, new))
    assert _callers(symbol) == {new.split()[1]}


def _with_go_and_rust(repo: Repo) -> None:
    for path, text in {**GO, **NOT_QUICK}.items():
        repo.write(path, text)
    repo.commit("go and rust")
    build(repo.path, _db(repo), incremental=False)


def _stderr(symbol: str) -> str:
    return CliRunner().invoke(cli, ["callers", f"{symbol}:Function"], catch_exceptions=False).stderr


def test_only_a_language_that_says_so_has_a_quick_update() -> None:
    assert {plugin.id for plugin in load_plugins() if plugin.quick_update} == {"go", "python", "typescript"}


@pytest.mark.parametrize("committed", [False, True])
@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("src/lib.rs", NOT_QUICK["src/lib.rs"].replace("order", "bill")),
        ("src/more.rs", "pub fn more() -> u32 {\n    crate::total()\n}\n"),
        ("src/lib.rs", None),
        ("go.mod", GO["go.mod"].replace("shop", "store")),  # no file of a language that is waited for
    ],
)
def test_no_question_waits_for_a_language_whose_update_takes_long(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str, text: str | None, committed: bool
) -> None:
    _with_go_and_rust(repo)
    go, rust = _callers("cart.go:Total"), _callers("src/lib.rs:total")
    assert (go, rust) == ({"Order", "Tax"}, {"order"})
    if text is None:
        (repo.path / path).unlink()
    else:
        repo.write(path, text)
    if committed:
        repo.commit("edit")
    with monkeypatch.context() as nothing:
        _no_build(nothing)
        assert (_callers("cart.go:Total"), _callers("src/lib.rs:total")) == (go, rust)
        assert _callers("shop/cart.py:total") == {"order"}
        assert _stderr("shop/cart.py:total") == (
            f"{path} changed since the graph was built; the answer has it as before. `code-intel build --incremental` brings it in.\n"
        )
    _new_caller(repo)  # an edit in Python beside it
    said = _stderr("shop/cart.py:total")
    assert _callers("shop/cart.py:total") == {"order", "gift"} and "updating it" in said and path in said
    assert (_callers("cart.go:Total"), _callers("src/lib.rs:total")) == (go, rust)
    assert path in _stderr("shop/cart.py:total")
    build(repo.path, _db(repo), incremental=True)
    fresh = tmp_path / "fresh" / "graph.db"
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(_db(repo), fresh)
    assert not any(load_search(_db(repo)).diff(load_search(fresh)).values())
    assert _stderr("shop/cart.py:total") == ""


@pytest.mark.parametrize("why", ["a setting", "another version"])
def test_a_question_that_builds_the_whole_graph_leaves_no_edit_out(repo: Repo, monkeypatch: pytest.MonkeyPatch, why: str) -> None:
    _with_go_and_rust(repo)
    repo.write("src/lib.rs", NOT_QUICK["src/lib.rs"].replace("order", "more"))
    symbol = "src/lib.rs:total"
    assert "more" not in _callers(symbol) and "the answer has it as before" in _stderr(symbol)
    if why == "a setting":
        repo.write(".code-intel.toml", '[dead_code]\nroots = ["shop.cart.total"]\n')
    else:
        monkeypatch.setattr(code_intel, "__version__", "the next one")
    assert "more" in _callers(symbol)
    assert _stderr(symbol) == ""


def test_a_question_waits_for_what_a_tsconfig_extends_also_where_git_ignores_it(repo: Repo) -> None:
    repo.write("web/tsconfig.json", '{"extends": "../out/base.json"}\n')
    repo.write("web/more.ts", "import { total } from '@/cart'\n\nexport function more() {\n  return total()\n}\n")
    repo.write(".gitignore", ".code-intel/\nout/\n")
    _with_go_and_rust(repo)
    assert "more" not in _callers("web/cart.ts:total")
    repo.write("out/base.json", '{"compilerOptions": {"baseUrl": "../web", "paths": {"@/*": ["./*"]}}}\n')
    assert "more" in _callers("web/cart.ts:total")
    assert _stderr("web/cart.ts:total") == ""


#: What is saved in a Go project, and who calls `Total` then; the last of them only where no language is slow.
GO_EDITS: dict[str, tuple[dict[str, str | None], set[str]]] = {
    "an edit": ({"cart.go": GO["cart.go"].replace("Order", "Bill")}, {"Bill", "Tax"}),
    "a new file": ({"more.go": "package shop\n\nfunc More() int { return Total() }\n"}, {"Order", "Tax", "More"}),
    "a file goes": ({"tax.go": None}, {"Order"}),
    "a generated file that git ignores": (
        {".gitignore": ".code-intel/\nmore.go\n", "more.go": "package shop\n\nfunc More() int { return Total() }\n"},
        {"Order", "Tax"},
    ),
    "a half-written line": ({"cart.go": GO["cart.go"].replace("return Total()", "return Total(")}, {"Order", "Tax"}),
    "the module has another name": (
        {"go.mod": GO["go.mod"].replace("shop", "store"), "tax.go": GO["tax.go"].replace("Tax", "Vat")},
        {"Order", "Vat"},
    ),
}


@pytest.mark.parametrize("beside", ["Rust", "no slow language"])
@pytest.mark.parametrize("what", GO_EDITS)
def test_the_first_answer_after_an_edit_in_go_has_it(repo: Repo, tmp_path: Path, what: str, beside: str) -> None:
    for path, text in {**GO, **(NOT_QUICK if beside == "Rust" else {})}.items():
        repo.write(path, text)
    repo.commit("go")
    build(repo.path, _db(repo), incremental=False)
    assert _callers("cart.go:Total") == {"Order", "Tax"}
    files, callers = GO_EDITS[what]
    for path, text in files.items():
        if text is None:
            (repo.path / path).unlink()
        else:
            repo.write(path, text)
    assert _callers("cart.go:Total") == callers
    said = _stderr("cart.go:Total")
    if what == "a half-written line":
        assert "cart.go cannot be read now, line 5" in said
        return
    if what == "the module has another name" and beside == "Rust":
        assert said.startswith("go.mod changed since the graph was built")  # no file of a language that is waited for
        return
    assert said == ""
    fresh = tmp_path / "fresh" / "graph.db"
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(_db(repo), fresh)
    assert not any(load_search(_db(repo)).diff(load_search(fresh)).values())


def test_a_question_waits_for_a_module_of_go_that_was_downloaded(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also beside a slow language: only the Go files that import it are followed again."""
    monkeypatch.setenv("GOMODCACHE", str(tmp_path / "downloads"))
    repo.write("row.go", 'package shop\n\nimport "example.com/table"\n\nfunc row() { table.Pick(Red{}).Paint() }\n')
    repo.write("red.go", "package shop\n\ntype Red struct{}\n\nfunc (Red) Paint() {}\n")
    monkeypatch.setitem(GO, "go.mod", GO["go.mod"] + "\nrequire example.com/table v1.2.0\n")
    _with_go_and_rust(repo)
    painted = ["callers", "red.go:Red.Paint:Method", "--json"]
    assert not json.loads(CliRunner().invoke(cli, painted, catch_exceptions=False).stdout)["callers"]
    module = tmp_path / "downloads" / "example.com" / "table@v1.2.0"
    module.mkdir(parents=True)
    (module / "table.go").write_text("package table\n\nfunc Pick[T any](t T) T { return t }\n")
    said = CliRunner().invoke(cli, painted, catch_exceptions=False)
    assert "updating it" in said.stderr and [row["name"] for row in json.loads(said.stdout)["callers"]] == ["row"]
    fresh = tmp_path / "fresh" / "graph.db"
    build(repo.path, fresh, incremental=False)
    assert not stored_db_diff(_db(repo), fresh)
    _no_build(monkeypatch)
    assert _callers("shop/cart.py:total") == {"order"} and _stderr("shop/cart.py:total") == ""


@pytest.mark.parametrize("change", ["a commit alone", "a workflow", "a setting of Python", "a setup.py", "most files of Python"])
def test_no_question_builds_the_whole_graph_where_that_takes_long(repo: Repo, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    repo.write("pyproject.toml", '[project]\nname = "shop"\nversion = "1"\n')
    for n in range(30):
        repo.write(f"shop/m{n}.py", "from shop.tax import rate\n\nrate()\n")
    _with_go_and_rust(repo)
    if change == "most files of Python":
        for n in range(30):
            repo.write(f"shop/m{n}.py", f"from shop.cart import total\n\n\ndef m{n}():\n    return total(1)\n")
        assert len(_callers("shop/cart.py:total")) == 31
        assert json.loads((_db(repo).parent / "freshness.jsonl").read_text().splitlines()[-1])["incremental"]
        return
    if change == "a commit alone":
        repo.write("notes.txt", "of no language\n")
    if change == "a workflow":
        repo.write(".github/workflows/ci.yml", "on: push\njobs:\n  one:\n    steps:\n      - run: python shop/order.py\n")
    if change == "a setup.py":
        repo.write("setup.py", "from setuptools import setup\n\nsetup(name='shop', package_dir={'': 'shop'})\n")
    if change == "a setting of Python":
        repo.write("pyproject.toml", '[project]\nname = "shop"\nversion = "1"\nscripts = { rate = "shop.tax:rate" }\n')
    repo.commit("change")
    if change in ("a workflow", "a setting of Python"):  # what the stages over the whole graph read, and no more
        assert _callers("shop/cart.py:total") == {"order"}
        assert json.loads((_db(repo).parent / "freshness.jsonl").read_text().splitlines()[-1])["incremental"]
    _no_build(monkeypatch)
    assert _callers("shop/cart.py:total") == {"order"}


@pytest.mark.parametrize("when", ["after its options were read", "while it waits", "just before its own build"])
@pytest.mark.parametrize("apart", [False, True], ids=["a command", "a server"])
def test_a_question_keeps_what_another_build_leaves_out(repo: Repo, monkeypatch: pytest.MonkeyPatch, when: str, apart: bool) -> None:
    """Somebody builds with ``--exclude`` while a question is worked out that began on the graph before."""
    build(repo.path, _db(repo), incremental=False)
    repo.write("shop/gift.py", "from shop.cart import total\n\n\ndef gift():\n    return total(3)\n")
    others = [["build", "--repo", str(repo.path), "--exclude", "shop/order.py"]]
    update, wait, origin = ask._update, RevisionStore.wait, ask._origin

    def another_builds() -> bool:
        ran = bool(others)
        while others:
            assert CliRunner().invoke(cli, others.pop(), catch_exceptions=False).exit_code == 0
        return ran

    def updates(*args: Any, **kwargs: Any) -> bool:
        another_builds()
        return update(*args, **kwargs)

    def of_before(*args: Any, **kwargs: Any) -> Any:
        found = origin(*args, **kwargs)
        another_builds()
        return found

    if when == "after its options were read":
        monkeypatch.setattr(ask, "_origin", of_before)
    elif when == "while it waits":
        monkeypatch.setattr(RevisionStore, "wait", lambda store: another_builds() or wait(store))
    else:
        monkeypatch.setattr(ask, "_update", updates)
    up_to_date(_db(repo), repo.path, apart=apart)
    names = {node.name for node in load(resolve_graph(_db(repo))).iter_nodes()}
    assert "gift" in names and "order" not in names


def test_a_question_waits_for_a_setting_that_moves_an_import_of_typescript(repo: Repo) -> None:
    leads_to = '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["%s/*"]}}}\n'
    repo.write("tsconfig.json", leads_to % "web")
    repo.write("web/sheet.ts", "import { total } from '@/cart'\n\nexport function sheet() {\n  return total()\n}\n")
    _with_go_and_rust(repo)
    assert _callers("web/cart.ts:total") == {"page", "sheet"}
    repo.write("tsconfig.json", leads_to % "other")
    assert _callers("web/cart.ts:total") == {"page"}
    assert json.loads((_db(repo).parent / "freshness.jsonl").read_text().splitlines()[-1])["incremental"]


def test_nothing_is_built_while_nothing_changes(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    build(repo.path, _db(repo), incremental=False)
    _saved(repo)
    assert _callers("shop/cart.py:total") == {"quote"}  # built, with an edit that is not committed
    _no_build(monkeypatch)
    for _ in range(2):
        assert _callers("shop/cart.py:total") == {"quote"}


#: What ``run`` gives is what the lambda gives: a type variable is solved, which no rule of the call tracer does.
ONLY_A_CHECKER = """from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")


class Cart:
    def pay(self): ...


def run(make: Callable[[], T]) -> T: ...


def pay_all(carts: list[Cart]):
    run(lambda: carts[0]).pay()
"""


@pytest.mark.skipif(native_program("python") is None, reason="pyrefly is not installed")
def test_a_type_checker_that_never_answers_holds_up_one_question(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    program = tmp_path / "killed"
    program.write_text("#!/bin/sh\nkill -9 $$\n")
    program.chmod(0o755)
    repo.write("shop/typed.py", ONLY_A_CHECKER)
    monkeypatch.setenv("CODE_INTEL_CHECKER", "1")
    with monkeypatch.context() as dying:
        dying.setattr("pipeline.languages.python_checker.native_program", lambda language: program)
        build(repo.path, _db(repo), incremental=False)
        assert _callers("shop/typed.py:Cart.pay", kind="Method") == set()  # it is asked once more, as it may have been killed by chance
        with monkeypatch.context() as asked_again:
            _no_build(asked_again)
            for _ in range(2):
                assert _callers("shop/tax.py:rate") == {"total"}
        build(repo.path, _db(repo), incremental=True)
    build(repo.path, _db(repo), incremental=True)  # it answers again: a build asks it each time, though nothing was edited
    assert _callers("shop/typed.py:Cart.pay", kind="Method") == {"pay_all"}


def test_a_question_says_why_it_builds(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    build(repo.path, _db(repo), incremental=False)
    asked = lambda: CliRunner().invoke(cli, ["callers", "shop/tax.py:rate:Function"], catch_exceptions=False).stderr  # noqa: E731
    assert asked() == ""
    repo.write("setup.py", "from setuptools import setup\n\nsetup(name='shop')\n")  # which no update can follow yet, so everything is built
    assert asked() == "The code changed since the graph was built: updating it...\n"
    monkeypatch.setattr("code_intel.__version__", "0.0.1")
    said = asked()
    assert "is from another version of code-intel, or of other settings" in said and "code changed" not in said
    assert asked() == ""


def test_a_graph_with_a_name_of_its_own(repo: Repo, tmp_path: Path) -> None:
    """``--db`` names the file, and the comparison looks for that one."""
    shop = tmp_path / "graphs" / "shop.db"
    build(repo.path, shop, incremental=False)
    revisions = {path.name for path in RevisionStore(shop.parent).reuse_order()}
    for _ in range(2):
        asked = CliRunner().invoke(cli, ["callers", "shop/tax.py:rate:Function", "--db", str(shop)], catch_exceptions=False)
        assert asked.exit_code == 0 and asked.stderr == "", asked.stderr
    again = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(shop), "--incremental"], catch_exceptions=False)
    assert "nothing to build" in again.output, again.output
    assert {path.name for path in RevisionStore(shop.parent).reuse_order()} == revisions
    assert _callers("shop/tax.py:rate", "--db", str(shop)) == {"total"}
    wrong = CliRunner().invoke(cli, ["callers", "shop/tax.py:rate:Function", "--db", str(shop.with_name("other.db"))])
    assert wrong.exit_code == 1 and "no graph at" in wrong.output  # the graph beside it says nothing of this name


def _two(tmp_path: Path) -> dict[str, Repo]:
    """Two projects, each with a function of the same name, called by one of its own."""
    projects = {name: Repo(tmp_path / name) for name in ("one", "two")}
    for name, project in projects.items():
        project.write("lib.py", "def base():\n    return 1\n")
        project.write(f"{name}.py", f"from lib import base\n\n\ndef {name}_a():\n    return base()\n")
        for i in range(8):
            project.write(f"pad{i}.py", f"def pad{i}():\n    return {i}\n")
        project.commit(name)
    return projects


def _calls_more(project: Repo, what: str) -> None:
    project.write(f"{what}.py", f"from lib import base\n\n\ndef {what}():\n    return base()\n")


def test_two_projects_have_their_graphs_in_one_folder(tmp_path: Path) -> None:
    """Edits in turns in both, with nobody building: each name answers with the code of its own project."""
    projects, folder = _two(tmp_path), tmp_path / "graphs"
    callers = {name: {f"{name}_a"} for name in projects}
    for name, project in projects.items():
        build(project.path, folder / f"{name}.db", incremental=False)
    for turn, name in enumerate(("two", "one", "two", "one")):
        _calls_more(projects[name], f"{name}_b{turn}")
        callers[name].add(f"{name}_b{turn}")
        for each in (*projects, *projects):
            assert _callers("lib.py:base", "--db", str(folder / f"{each}.db")) == callers[each]


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a folder that this user may not write")
@pytest.mark.parametrize("shared", [False, True], ids=["with its own state", "from when all names shared one"])
def test_the_graph_of_an_older_version_is_not_called_damaged(repo: Repo, tmp_path: Path, shared: bool) -> None:
    """This version cannot read its database, and it kept no sums. In a folder that may not be written it is copied, to be built again."""
    db = tmp_path / "graphs" / "one.db"
    build(repo.path, db, incremental=False)
    [graph] = as_it_was(db.parent, "one.db") if shared else [graph_dir(db)]
    if not shared:
        (graph / "graph.db").write_bytes(b"KUZU and more")
    as_before_the_sums(graph)
    manifest = json.loads((graph / "manifest.json").read_text())
    (graph / "manifest.json").write_text(json.dumps({**manifest, "graph_format": -1, "inputs_digest": "older"}))
    shutil.rmtree(repo.path / ".git/code-intel")
    folders = [db.parent, *(path for path in db.parent.rglob("*") if path.is_dir())]
    for folder in folders:
        folder.chmod(0o555)
    try:
        asked = CliRunner().invoke(cli, ["callers", "shop/cart.py:total:Function", "--db", str(db), "--repo", str(repo.path)])
    finally:
        for folder in folders:
            folder.chmod(0o755)
    assert asked.exit_code == 0 and "order" in asked.stdout, asked.output
    assert "is from another version of code-intel" in asked.stderr and "is damaged:" not in asked.stderr


def test_two_projects_with_graphs_in_one_folder_are_asked_at_once(tmp_path: Path) -> None:
    projects, folder = _two(tmp_path), tmp_path / "graphs"
    for name, project in projects.items():
        build(project.path, folder / f"{name}.db", incremental=False)
        _calls_more(project, f"{name}_b")
    command = [sys.executable, "-P", "-m", "code_intel.cli", "callers", "lib.py:base:Function", "--json", "--db"]
    asked = {
        name: [
            subprocess.Popen([*command, str(folder / f"{name}.db")], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for _ in "ab"
        ]
        for name in projects
    }
    for name, processes in asked.items():
        for process in processes:
            answer, said = process.communicate(timeout=120)
            assert process.returncode == 0, said
            assert {row["name"] for row in json.loads(answer)["callers"]} == {f"{name}_a", f"{name}_b"}


@pytest.mark.parametrize("own", [True, False], ids=["its own last build is there", "only a copy is there"])
def test_graphs_from_when_all_names_in_a_folder_shared_one_state(tmp_path: Path, own: bool) -> None:
    """Nothing says of which project a mere copy is, so the user does. Until then the command says to build."""
    projects, folder = _two(tmp_path), tmp_path / "graphs"
    for name, project in projects.items():
        build(project.path, folder / f"{name}.db", incremental=False)
    first, _ = as_it_was(folder, "one.db", "two.db")
    if not own:
        shutil.rmtree(first)
    for project in projects.values():
        _calls_more(project, "more")
    told = [] if own else ["--repo", str(projects["one"].path)]
    if not own:
        alone = CliRunner().invoke(cli, ["callers", "lib.py:base:Function", "--db", str(folder / "one.db")])
        assert alone.exit_code == 1 and "Run `code-intel build`" in alone.output
    for name in projects:
        assert _callers("lib.py:base", "--db", str(folder / f"{name}.db"), *(told if name == "one" else [])) == {f"{name}_a", "more"}
    assert list((folder / "graphs").iterdir()) == []


def test_the_comparison_does_not_load_the_build() -> None:
    ask = (
        "import sys, code_intel.freshness.ask; print(*[m for m in ('code_intel.cli', 'code_intel.freshness.refresh') if m in sys.modules])"
    )
    assert subprocess.run([sys.executable, "-c", ask], capture_output=True, text=True, check=True).stdout.strip() == ""


def test_the_graph_keeps_the_options_of_its_build(repo: Repo) -> None:
    CliRunner().invoke(cli, ["build", "--exclude", "shop/order.py", "--no-language", "go"], catch_exceptions=False)
    _new_caller(repo)
    _git(repo, "add", "-A")
    assert _callers("shop/cart.py:total") == {"gift"}
    assert not any(name.startswith("cart.go:") for name in load_search(_db(repo)).text_reprs)


def test_servers_share_one_update_for_the_same_edit(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    build(repo.path, _db(repo), incremental=False)
    _saved(repo)
    together = threading.Barrier(2, timeout=30)
    look, run = ask._look, subprocess.run
    starts: list[int] = []
    answers: list[Path] = []

    def compare(*args, **kwargs):
        found = look(*args, **kwargs)
        if not starts:
            together.wait()
        return found

    def count(command, *args, **kwargs):
        if "--for-a-question" in command:
            starts.append(1)
        return run(command, *args, **kwargs)

    monkeypatch.setattr(ask, "_look", compare)
    monkeypatch.setattr(subprocess, "run", count)
    servers = [threading.Thread(target=lambda: answers.append(up_to_date(_db(repo), apart=True))) for _ in range(2)]
    for server in servers:
        server.start()
    for server in servers:
        server.join(60)
    assert answers == [resolve_graph(_db(repo))] * 2
    assert "quote" in {node.name for node in load(answers[0]).iter_nodes()}
    assert len(starts) == 1


def test_a_stopped_server_without_a_writer_cannot_hold_up_the_next_edit(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    build(repo.path, _db(repo), incremental=False)
    _saved(repo)
    clock = 0.0

    def last_sleep(seconds: float) -> None:
        nonlocal clock
        assert clock == 0  # the comparison after waiting must not start the wait all over again
        _new_caller(repo)
        clock += seconds

    monkeypatch.setattr(revisions, "time", SimpleNamespace(monotonic=lambda: clock, sleep=last_sleep))
    store = RevisionStore(_db(repo).parent)
    with store.starting_update(revisions.UpdateWait()) as held:
        assert held
        answer = up_to_date(_db(repo), apart=True, _wait=revisions.UpdateWait(0.001))
    assert {"gift", "quote"} <= {node.name for node in load(answer).iter_nodes()}


def test_a_build_that_runs_is_waited_for(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    _saved(repo)
    store, answers = RevisionStore(_db(repo).parent), []
    with store.lock():
        asking = threading.Thread(target=lambda: answers.append(up_to_date(_db(repo))))
        asking.start()
        asking.join(0.5)
        assert asking.is_alive() and not answers
    asking.join(60)
    assert answers == [graph_dir(_db(repo)) / "graph.db"]
    assert _callers("shop/cart.py:total") == {"quote"}


def test_the_first_question_builds_the_first_graph_outside_of_the_project(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _callers("shop/cart.py:total") == {"order"}
    _saved(repo)
    assert _callers("shop/cart.py:total") == {"quote"}
    assert not (repo.path / ".code-intel").exists()
    assert len(list((tmp_path / "cache" / "code-intel" / "graphs").iterdir())) == 1
    build(repo.path, _db(repo), incremental=False)
    _no_build(monkeypatch)
    assert up_to_date(_db(repo)) == graph_dir(_db(repo)) / "graph.db"  # the project's own, once there is one


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a folder that this user may not write")
@pytest.mark.parametrize("reason", ["read only", "read only with all that is in it", "a link"])
def test_a_graph_beside_which_nothing_may_be_written(repo: Repo, tmp_path: Path, reason: str) -> None:
    build(repo.path, _db(repo), incremental=False)
    state = _db(repo).parent
    if reason == "a link":
        state.rename(tmp_path / "elsewhere")
        state.symlink_to(tmp_path / "elsewhere")
    published = RevisionStore(state).current()
    _saved(repo)
    locked = {"read only": [state], "a link": []}.get(reason, [state, *state.rglob("*")])
    for path in locked:
        path.chmod(path.stat().st_mode & ~0o222)
    try:
        assert _callers("shop/cart.py:total") == {"quote"}
    finally:
        for path in locked:
            path.chmod(path.stat().st_mode | 0o200)
    assert RevisionStore(state).current() == published


def test_code_that_is_not_on_this_machine(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build(repo.path, tmp_path / "copy" / "graph.db", incremental=False)
    monkeypatch.chdir(tmp_path)
    shutil.move(repo.path, tmp_path / "gone")
    assert _callers("shop/cart.py:total", "--db", str(tmp_path / "copy" / "graph.db")) == {"order"}


@pytest.mark.parametrize("how", ["moved", "copied", "copied, and the first one is gone"])
def test_a_project_that_moved_with_its_graph(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str) -> None:
    """The graph was built for another folder, which is still there after a copy."""
    build(repo.path, _db(repo), incremental=False)
    there = tmp_path / "there"
    monkeypatch.chdir(tmp_path)
    shutil.move(repo.path, there) if how == "moved" else shutil.copytree(repo.path, there, symlinks=True)
    if how.endswith("gone"):
        shutil.rmtree(repo.path)
    monkeypatch.chdir(there)
    (there / "shop/order.py").write_text("from shop.cart import total\n\n\ndef quote():\n    return total(3)\n")
    assert _callers("shop/cart.py:total") == {"quote"}
    assert resolve_repo_root(there / ".code-intel" / "graph.db") == there.resolve()
    _no_build(monkeypatch)
    assert _callers("shop/cart.py:total") == {"quote"}
    if how == "copied":
        monkeypatch.chdir(repo.path)
        assert _callers("shop/cart.py:total") == {"order"}


def test_a_worktree_that_shares_the_graph_by_a_link(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    build(repo.path, _db(repo), incremental=False)
    published = RevisionStore(_db(repo).parent).current()
    _git(repo, "worktree", "add", "-q", "-b", "side", str(tmp_path / "side"))
    (tmp_path / "side" / ".code-intel").symlink_to(_db(repo).parent)
    monkeypatch.chdir(tmp_path / "side")
    (tmp_path / "side/shop/order.py").write_text("from shop.cart import total\n\n\ndef quote():\n    return total(3)\n")
    assert _callers("shop/cart.py:total") == {"quote"}
    assert RevisionStore(_db(repo).parent).current() == published
    monkeypatch.chdir(repo.path)
    assert _callers("shop/cart.py:total") == {"order"}


def test_a_graph_of_another_project_stays_one(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``build --repo ../shop --db .code-intel/graph.db`` in a project of its own: its ``.code-intel/`` holds the graph of the shop,
    which answers for the shop alone, and is brought up to date from it."""
    here = Repo(tmp_path / "here")
    here.write("main.py", "def main():\n    return 1\n")
    here.commit("here")
    db = here.path / ".code-intel" / "graph.db"
    build(repo.path, db, incremental=False)
    monkeypatch.chdir(here.path)
    _saved(repo)
    refused = CliRunner().invoke(cli, ["callers", "shop/cart.py:total:Function"])
    assert refused.exit_code == 1 and "of another repository" in refused.output
    assert _callers("shop/cart.py:total", "--db", str(db), "--repo", str(repo.path)) == {"quote"}


def test_the_user_says_where_the_project_is_now(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "kept" / "graph.db"
    build(repo.path, db, incremental=False)
    monkeypatch.chdir(tmp_path)
    shutil.move(repo.path, tmp_path / "there")
    (tmp_path / "there/shop/order.py").write_text("from shop.cart import total\n\n\ndef quote():\n    return total(3)\n")
    assert _callers("shop/cart.py:total", "--db", str(db), "--repo", str(tmp_path / "there")) == {"quote"}


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a folder that this user may not write")
@pytest.mark.parametrize("edited", [False, True])
def test_where_neither_the_project_nor_the_home_may_be_written(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edited: bool
) -> None:
    """A container: the graph is part of the image, and the user has no home."""
    build(repo.path, _db(repo), incremental=False)
    locked, temporary = tmp_path / "locked", tmp_path / "temporary"
    locked.mkdir()
    temporary.mkdir()
    monkeypatch.setenv("XDG_CACHE_HOME", str(locked))
    monkeypatch.setattr("tempfile.tempdir", str(temporary))
    if edited:
        _saved(repo)
    for folder in (locked, _db(repo).parent):
        folder.chmod(0o555)
    try:
        assert _callers("shop/cart.py:total") == ({"quote"} if edited else {"order"})
    finally:
        for folder in (locked, _db(repo).parent):
            folder.chmod(0o755)
    assert bool(list(temporary.iterdir())) == edited  # a graph that is current is read where it is


def test_a_project_that_is_no_repository_any_more(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    (repo.path / ".git").rename(repo.path.parent / "gone")
    _saved(repo)
    assert _callers("shop/cart.py:total") == {"order"}
    assert _callers("shop/cart.py:total", "--db", str(_db(repo)), "--repo", str(repo.path)) == {"order"}


def test_where_git_gives_no_answer(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """No git program, or a project of another user: nothing says which files are the project's."""
    build(repo.path, _db(repo), incremental=False)
    monkeypatch.setenv("PATH", "/nowhere")
    assert _callers("shop/cart.py:total") == {"order"}


def test_the_graph_of_a_project_that_is_gone_is_forgotten(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    graphs = tmp_path / "cache" / "code-intel" / "graphs"
    for name in ("one", "two"):
        _git(repo, "worktree", "add", "-q", "-b", name, str(tmp_path / name))
        monkeypatch.chdir(tmp_path / name)
        assert _callers("shop/cart.py:total") == {"order"}
        (graphs / "mine").mkdir(exist_ok=True)  # not one of ours
        assert [folder.name.rpartition("-")[0] for folder in graphs.iterdir() if folder.name != "mine"] == [name]
        monkeypatch.chdir(repo.path)
        _git(repo, "worktree", "remove", "--force", str(tmp_path / name))
    assert (graphs / "mine").is_dir()


def test_a_first_question_asked_twice_at_once(repo: Repo) -> None:
    answers: list[Path] = []
    asking = [threading.Thread(target=lambda: answers.append(up_to_date(_db(repo)))) for _ in range(2)]
    _git(repo, "rm", "-q", "--cached", ".github/workflows/ci.yml")
    build(repo.path, _db(repo), incremental=False)
    _db(repo).parent.rename(repo.path.parent / "elsewhere")
    _db(repo).parent.symlink_to(repo.path.parent / "elsewhere")
    for thread in asking:
        thread.start()
    for thread in asking:
        thread.join(90)
    assert len(answers) == 2


def test_a_revision_named_by_its_path_stays(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    revision = graph_dir(_db(repo)) / "graph.db"
    _saved(repo)
    assert up_to_date(revision) == revision
    assert _callers("shop/cart.py:total", "--db", str(revision)) == {"order"}
    server = create_mcp_server(revision, repo_path=repo.path)
    for _ in range(2):  # the first question does not lead the server to the graph that is kept up to date
        answer = _ask(server, "shop/cart.py:total")
        assert "\n1 use of the last build at a line that does not name it now" in answer and " in quote | return total(3)\n" in answer
        assert "The graph has no call" not in answer


def test_a_graph_that_this_version_cannot_read_is_built_again(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    manifest = graph_dir(_db(repo)) / "manifest.json"
    manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "graph_format": -1, "inputs_digest": "older"}))
    (graph_dir(_db(repo)) / "graph.db").write_bytes(b"another kind of file")
    assert _callers("shop/cart.py:total") == {"order"}


@pytest.mark.parametrize("beside_a_link", [False, True], ids=["in the project", "where nothing may be written"])
def test_a_published_graph_without_its_database_is_built_again(repo: Repo, tmp_path: Path, beside_a_link: bool) -> None:
    """A copy that was cut off, or a folder that somebody cleaned."""
    build(repo.path, _db(repo), incremental=False)
    database = graph_dir(_db(repo)) / "graph.db"
    shutil.rmtree(database) if database.is_dir() else database.unlink()
    state = _db(repo).parent
    if beside_a_link:
        state.rename(tmp_path / "elsewhere")
        state.symlink_to(tmp_path / "elsewhere")
    before = sorted(p.name for p in (state / "graphs").iterdir())
    assert _callers("shop/cart.py:total") == {"order"}
    assert (sorted(p.name for p in (state / "graphs").iterdir()) == before) is beside_a_link


def _cut(graph: Path) -> None:
    os.truncate(graph / "graph.db", (graph / "graph.db").stat().st_size // 2)


def _without_a_call(graph: Path) -> None:
    """SQLite finds nothing wrong with it."""
    with contextlib.closing(sqlite3.connect(graph / "graph.db")) as file, file:
        assert file.execute("DELETE FROM Link WHERE type = 'CALLS'").rowcount


def _without_a_search_file(graph: Path) -> None:
    (graph / "bm25_body.json").unlink()


def _with_a_part_of_the_search_written_over(graph: Path) -> None:
    """It says that no word stands anywhere, and can be read."""
    [part] = (graph / "bm25_body.parts").glob("*.npy")
    counts = np.load(part)
    np.save(part, np.zeros_like(counts))


def _by_the_disk(name: str, keep: int = 0) -> Callable[[Path], None]:
    """No program wrote there, so the file has its size and its time still."""

    def damage(graph: Path) -> None:
        file, there = graph / name, (graph / name).stat()
        with file.open("r+b") as f:
            f.seek(keep)
            f.write(bytes(there.st_size - keep))
        os.utime(file, ns=(there.st_atime_ns, there.st_mtime_ns))

    return damage


def _answers() -> tuple[set[str], int, str]:
    asked = CliRunner().invoke(cli, ["explain", "the", "rate", "of", "the", "tax"])
    return _callers("shop/cart.py:total"), asked.exit_code, asked.stdout


DAMAGE = {
    "cut short": _cut,
    "without a call": _without_a_call,
    "without a search file": _without_a_search_file,
    "with a part of the search written over": _with_a_part_of_the_search_written_over,
    "pages that the disk lost": _by_the_disk("graph.db", 4096),
    "a search file that the disk lost": _by_the_disk("bm25_index.json"),
}


@pytest.mark.parametrize("damage", DAMAGE)
def test_the_first_question_mends_a_damaged_graph(repo: Repo, damage: str) -> None:
    build(repo.path, _db(repo), incremental=False)
    before = _answers()
    assert before[:2] == ({"order"}, 0)
    DAMAGE[damage](graph_dir(_db(repo)))
    first = CliRunner().invoke(cli, ["explain", "the", "rate", "of", "the", "tax"])
    assert (first.exit_code, first.stdout) == before[1:], first.output
    assert "is damaged" in first.stderr and "code changed" not in first.stderr
    assert _answers() == before


@pytest.mark.parametrize("damage", ["cut short", "without a call", "without a search file"])
def test_an_update_mends_a_damaged_graph(repo: Repo, damage: str) -> None:
    """Also where the times of the files say nothing."""
    build(repo.path, _db(repo), incremental=False)
    before, graph = _answers(), graph_dir(_db(repo))
    _timeless(DAMAGE[damage], graph)
    build(repo.path, _db(repo), incremental=True)
    assert graph_dir(_db(repo)) != graph and _answers() == before


@pytest.mark.parametrize(
    "config", [None, "", '[exclude]\npatterns = ["shop/tax.py"]\n'], ids=["no config", "an empty one", "one with patterns"]
)
@pytest.mark.parametrize("by", ["a question", "an update"])
@pytest.mark.parametrize("lost", ["manifest.json", "half of manifest.json", "build_options.json"])
def test_a_damaged_graph_is_built_again_with_its_own_options(repo: Repo, lost: str, by: str, config: str | None) -> None:
    """Not with those of an older one that is kept, and not with none."""
    if config is not None:
        repo.write(".code-intel.toml", config)
    build(repo.path, _db(repo), incremental=False)
    options = ["--exclude", "shop/order.py", "--no-language", "typescript"]
    assert CliRunner().invoke(cli, ["build", *options]).exit_code == 0
    before, graph = {node.id for node in load(_db(repo)).iter_nodes()}, graph_dir(_db(repo))
    assert not any("order" in each or each.startswith("web/") for each in before)
    file = graph / lost.rpartition(" ")[2]
    if lost.startswith("half"):
        os.truncate(file, file.stat().st_size // 2)
    else:
        file.unlink()
    if by == "a question":
        assert _callers("shop/cart.py:total") == set()
    else:
        assert CliRunner().invoke(cli, ["build", "--incremental", *options]).exit_code == 0
    assert graph_dir(_db(repo)) != graph and {node.id for node in load(_db(repo)).iter_nodes()} == before


def test_each_graph_says_its_own_options_twice(repo: Repo) -> None:
    """After an update that a question began, and after one that somebody gave no options."""
    repo.write(".code-intel.toml", "")
    assert CliRunner().invoke(cli, ["build", "--exclude", "shop/order.py"]).exit_code == 0
    _new_caller(repo)
    assert _callers("shop/cart.py:total") == {"gift"}
    (graph_dir(_db(repo)) / "build_options.json").unlink()
    assert _callers("shop/cart.py:total") == {"gift"}
    assert CliRunner().invoke(cli, ["build", "--incremental"]).exit_code == 0
    (graph_dir(_db(repo)) / "build_options.json").unlink()
    assert _callers("shop/cart.py:total") == {"gift", "order"}


@pytest.mark.parametrize(
    ("alone", "odd"),
    [
        (False, {"frontend": 5}),
        (False, {"exclude": "shop"}),
        (False, {"exclude": [5]}),
        (False, {"built_in": ["shop"]}),
        (True, {"exclude_file": 5}),
        (True, {"config": None}),
    ],
    ids=str,
)
def test_options_of_an_odd_shape_are_not_taken(repo: Repo, alone: bool, odd: dict[str, object]) -> None:
    """Those in the manifest are. Where that is ``alone`` and has the odd ones, it still says which files were left out, as in a graph from
    before the options were kept."""
    repo.write("patterns", '[exclude]\npatterns = ["shop/order.py"]\n')
    assert CliRunner().invoke(cli, ["build", "--config", "patterns"]).exit_code == 0
    file, manifest = (graph_dir(_db(repo)) / name for name in ("build_options.json", "manifest.json"))
    right = json.loads(file.read_text())
    if alone:
        file.unlink()
        manifest.write_text(json.dumps({**json.loads(manifest.read_text()), "options": {**right, **odd}}))
        right |= {"config": "", "exclude": ["shop/order.py"]}
    else:
        file.write_text(json.dumps({**right, **odd}))
    assert _callers("shop/cart.py:total") == set()
    assert json.loads((graph_dir(_db(repo)) / file.name).read_text()) == right


@pytest.mark.parametrize("option", ["--exclude-file", "--config"])
@pytest.mark.parametrize("lost", ["manifest.json", "build_options.json"])
def test_a_project_that_moved_keeps_the_options_of_a_damaged_graph(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lost: str, option: str
) -> None:
    """The file with the patterns moved with it."""
    repo.write("patterns", "shop/order.py\n" if option == "--exclude-file" else '[exclude]\npatterns = ["shop/order.py"]\n')
    assert CliRunner().invoke(cli, ["build", option, "patterns"]).exit_code == 0
    assert _callers("shop/cart.py:total") == set()
    there = tmp_path / "there"
    monkeypatch.chdir(tmp_path)
    shutil.move(repo.path, there)
    monkeypatch.chdir(there)
    (graph_dir(there / ".code-intel/graph.db") / lost).unlink()
    assert _callers("shop/cart.py:total") == set()


def _timeless(damage: Callable[[Path], None], graph: Path) -> None:
    """The damage, and each file has its time still."""
    times = {file: file.stat().st_mtime_ns for file in graph.iterdir()}
    damage(graph)
    for file in graph.iterdir():
        os.utime(file, ns=(times[file], times[file]))


@pytest.mark.parametrize("older", ["without a call", "pages that the disk lost", "without a call, from before the sums", "whole"])
def test_an_older_graph_takes_the_place_of_a_damaged_one_only_where_it_is_whole(repo: Repo, older: str) -> None:
    """Two builds of the same code. No question looks at the older one any more, so nobody has seen what became of it."""
    build(repo.path, _db(repo), incremental=False)
    before, first = _answers(), graph_dir(_db(repo))
    build(repo.path, _db(repo), incremental=False)
    assert _answers() == before and graph_dir(_db(repo)) != first
    if older != "whole":
        _timeless(DAMAGE[older.partition(",")[0]], first)
    if older.endswith("the sums"):
        as_before_the_sums(first)
        shutil.rmtree(repo.path / ".git/code-intel")
    _cut(graph_dir(_db(repo)))
    assert _callers("shop/cart.py:total") == before[0]
    assert (graph_dir(_db(repo)) == first) is (older == "whole")
    assert _answers() == before


def test_a_kept_graph_whose_digest_is_no_text_stops_no_question(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    first = graph_dir(_db(repo))
    build(repo.path, _db(repo), incremental=False)
    (first / "sources.sha256").write_bytes(b"\xa5\xff")
    _saved(repo)
    assert _callers("shop/cart.py:total") == {"quote"}


def test_a_damaged_graph_of_several_repositories_is_mended(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Their folder is in no repository, so no note of git's says what the build wrote. The older graph of the same code is damaged, too."""
    _two(tmp_path)
    (tmp_path / ".code-intel.toml").write_text("".join(f'[[repos]]\nname = "{name}"\npath = "{name}"\n' for name in ("one", "two")))
    monkeypatch.chdir(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    build(tmp_path, db, incremental=False)
    assert _callers("one/lib.py:base") == {"one_a"}
    older = graph_dir(db)
    build(tmp_path, db, incremental=False)
    _timeless(_without_a_call, older)
    _without_a_call(graph_dir(db))
    assert _callers("one/lib.py:base") == {"one_a"}


@pytest.mark.parametrize("sums", ["beside it", "in the note alone"])
def test_a_damaged_graph_beside_which_nothing_may_be_written(repo: Repo, tmp_path: Path, sums: str) -> None:
    """What is made of it in the user's cache has nothing of it. The note is of a build from before the sums."""
    build(repo.path, _db(repo), incremental=False)
    before, state, graph = _answers(), _db(repo).parent, graph_dir(_db(repo))
    if sums != "beside it":
        as_before_the_sums(graph)
        (graph / NOTE).unlink()
        made_here.MadeHere(repo.path).note_build(graph.name, made_here.digests_of(graph))
    state.rename(tmp_path / "elsewhere")
    state.symlink_to(tmp_path / "elsewhere")
    _without_a_call(graph_dir(_db(repo)))
    assert _answers() == before


def test_a_damaged_copy_of_a_graph_is_mended(repo: Repo, tmp_path: Path) -> None:
    """The note that came along says that nobody has written in the files of the first one."""
    build(repo.path, _db(repo), incremental=False)
    copy = tmp_path / "copy" / "graph.db"
    shutil.copytree(_db(repo).parent, copy.parent)
    _without_a_call(graph_dir(copy))
    assert _callers("shop/cart.py:total", "--db", str(copy), "--repo", str(repo.path)) == {"order"}


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a file that this user may not read")
@pytest.mark.parametrize("beside_a_link", [False, True], ids=["in the project", "where nothing may be written"])
@pytest.mark.parametrize("name", ["graph.db", "names.json", "bm25_index.parts"])
def test_a_graph_of_which_a_file_may_not_be_read_is_mended(repo: Repo, tmp_path: Path, name: str, beside_a_link: bool) -> None:
    """Nothing of it is copied, so nothing stops at that file."""
    build(repo.path, _db(repo), incremental=False)
    before, state, graph = _answers(), _db(repo).parent, graph_dir(_db(repo))
    _cut(graph)
    (graph / name).chmod(0)
    if beside_a_link:
        state.rename(tmp_path / "elsewhere")
        state.symlink_to(tmp_path / "elsewhere")
    try:
        assert _answers() == before
    finally:
        for folder in [graph, *(tmp_path / "elsewhere/graphs").glob("*")]:
            if (folder / name).exists():
                (folder / name).chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a folder that this user may not write")
def test_a_damaged_graph_that_nothing_can_build_again(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """No folder may be written, not the cache and not the temporary one."""
    build(repo.path, _db(repo), incremental=False)
    _without_a_call(graph_dir(_db(repo)))
    locked = [_db(repo).parent, tmp_path / "home", tmp_path / "temporary"]
    monkeypatch.setenv("XDG_CACHE_HOME", str(locked[1]))
    monkeypatch.setattr("tempfile.tempdir", str(locked[2]))
    for folder in locked:
        folder.mkdir(exist_ok=True)
        folder.chmod(0o555)
    try:
        asked, updated = (
            CliRunner().invoke(cli, command) for command in (["callers", "shop/cart.py:total:Function"], ["build", "--incremental"])
        )
    finally:
        for folder in locked:
            folder.chmod(0o755)
    for ended, says in ((asked, "may write neither"), (updated, "the right to write")):
        assert ended.exit_code == 1 and isinstance(ended.exception, SystemExit), ended.output
        assert says in ended.stderr and "`code-intel build`" in ended.stderr
    assert not asked.stdout


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a file that this user may not write")
def test_a_question_where_another_user_made_the_lock(repo: Repo) -> None:
    """No build can run there, so the graph of the answer is one in the user's own folder."""
    build(repo.path, _db(repo), incremental=False)
    lock = _db(repo).parent / "build.lock"
    lock.chmod(0o444)
    _without_a_call(graph_dir(_db(repo)))
    assert _callers("shop/cart.py:total") == {"order"}
    _saved(repo)
    assert _callers("shop/cart.py:total") == {"quote"}


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a folder that this user may not write")
@pytest.mark.parametrize("which", ["a sound graph", "a damaged one", "one that nothing vouches for"])
def test_a_question_in_a_sandbox_that_may_write_nowhere(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str) -> None:
    """There the system has no temporary folder either. The note beside the graph is one of the version before, without times."""
    build(repo.path, _db(repo), incremental=False)
    graph = graph_dir(_db(repo))
    note = json.loads((graph / NOTE).read_text())
    own = {path: found.rpartition(" ")[0] for path, found in note["files"].items() if str(found).startswith("same ")}
    (graph / NOTE).write_text(json.dumps({**note, "files": {**note["files"], **own}}))
    if which == "a damaged one":
        _without_a_call(graph)
    elif which == "one that nothing vouches for":
        as_before_the_sums(graph)
        shutil.rmtree(repo.path / ".git/code-intel")

    def none() -> str:
        raise FileNotFoundError("No usable temporary directory found")

    monkeypatch.setattr("tempfile.gettempdir", none)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "home"))
    locked = [tmp_path / "home", *(path for path in (_db(repo).parent, *_db(repo).parent.rglob("*")) if path.is_dir())]
    locked[0].mkdir()
    for folder in locked:
        folder.chmod(0o555)
    try:
        asked = CliRunner().invoke(cli, ["callers", "shop/cart.py:total:Function"])
    finally:
        for folder in locked:
            folder.chmod(0o755)
    if which == "a damaged one":
        assert asked.exit_code == 1 and isinstance(asked.exception, SystemExit) and not asked.stdout, asked.output
        assert asked.stderr.startswith("Error: ") and "may write neither" in asked.stderr and "`code-intel build`" in asked.stderr
    else:
        assert asked.exit_code == 0 and "order" in asked.stdout and not asked.stderr, asked.output


def _refused(*more: str) -> str:
    """What a build says that ends with one sentence."""
    ended = CliRunner().invoke(cli, ["build", *more])
    assert ended.exit_code == 1 and isinstance(ended.exception, SystemExit), ended.output
    return " ".join(ended.stderr.splitlines()[-2:])


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a folder that this user may not write")
@pytest.mark.parametrize("folder", [".code-intel", ".code-intel/graphs"])  # CURRENT lies in the first, each graph in the second
def test_an_update_that_cannot_be_published_leaves_nothing_behind(repo: Repo, folder: str) -> None:
    build(repo.path, _db(repo), incremental=False)
    _without_a_call(graph_dir(_db(repo)))
    graphs = _db(repo).parent / "graphs"
    kept = sorted(graphs.iterdir())
    (repo.path / folder).chmod(0o555)
    try:
        for _ in range(2):
            assert f"Next: give this user the right to write in {Path.cwd() / folder}, then run" in _refused("--incremental")
            assert sorted(graphs.iterdir()) == kept
    finally:
        (repo.path / folder).chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a folder that this user may not write")
@pytest.mark.parametrize("db", [[], ["--db", "new/one.db"]], ids=" ".join)
def test_a_first_build_in_a_project_that_may_only_be_read(repo: Repo, db: list[str]) -> None:
    repo.path.chmod(0o555)
    try:
        assert f"Next: give this user the right to write in {Path.cwd()}, then run" in _refused(*db)
    finally:
        repo.path.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="needs a file that this user may not read")
@pytest.mark.parametrize(
    ("what", "left", "asked", "right"),
    [
        ("a setting", 0, "to it", 0o600),
        ("a folder of the sources", 0, "to open {}", 0o500),
        ("git itself", 0, "to it", 0o700),
        ("a part of the graph", 0, "to it", 0o700),
        ("the lock", 0, "to it", 0o600),
        ("the graph", 0, "to open {} and write in it", 0o700),
        ("the graph", 0o444, "to open {} and write in it", 0o700),  # it may be listed and not entered
        ("all graphs", 0, "to open {} and write in it", 0o700),
    ],
)
def test_a_build_asks_for_the_right_to_what_the_system_refused(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str, left: int, asked: str, right: int
) -> None:
    """The system names it, and it can be another thing than a file of the project, or lie behind a folder that is closed. The right that the
    sentence asks for is enough."""
    repo.write(".code-intel.toml", '[exclude]\npatterns = ["omit/"]\n')
    repo.write("srv/go.mod", GO["go.mod"])
    repo.write("srv/cart.go", GO["cart.go"])
    build(repo.path, _db(repo), incremental=False)
    _saved(repo)
    refused = {
        "a setting": repo.path / "srv/go.mod",
        "a folder of the sources": repo.path / "srv",
        "git itself": tmp_path / "bin/git",
        "a part of the graph": graph_dir(_db(repo)) / "bm25_index.parts",
        "the lock": _db(repo).parent / "build.lock",
        "the graph": graph_dir(_db(repo)),
        "all graphs": _db(repo).parent / "graphs",
    }[what]
    if what == "git itself":
        refused.parent.mkdir()
        refused.write_text(f'#!/bin/sh\nexec {shutil.which("git")} "$@"\n')
        monkeypatch.setenv("PATH", str(refused.parent))
    refused.chmod(left)
    try:
        said = _refused("--incremental")
        refused.chmod(right)
        after = CliRunner().invoke(cli, ["build", "--incremental"])
    finally:
        refused.chmod(0o755)
    place = Path.cwd() / refused.relative_to(repo.path) if refused.is_relative_to(repo.path) else refused
    assert "Permission denied" in said and f"Next: give this user the right {asked.format(place)}, then run" in said
    assert after.exit_code == 0, after.output


def _by_sqlite(code: int) -> sqlite3.Error:
    exc = sqlite3.OperationalError("not stored")
    exc.sqlite_errorcode = code
    return exc


@pytest.mark.parametrize(
    ("error", "cure"),
    [
        (OSError("100000 requested and 4096 written"), "make room on the disk of .code-intel"),  # numpy, without a number of the system
        (OSError(errno.ENOSPC, "No space left on device"), "make room on the disk of .code-intel"),
        (OSError(errno.EDQUOT, "Disc quota exceeded"), "make room on the disk of .code-intel"),
        (_by_sqlite(sqlite3.SQLITE_FULL), "make room on the disk of .code-intel"),
        (
            OSError(errno.EROFS, "Read-only file system", ".code-intel/graphs/new/a"),
            "give the graph another place with `--db`, or make the disk of .code-intel/graphs/new/a writable",
        ),
        (_by_sqlite(sqlite3.SQLITE_READONLY), "give the graph another place with `--db`, or make .code-intel writable"),
        (_by_sqlite(sqlite3.SQLITE_READONLY_DIRECTORY), "give the graph another place with `--db`, or make .code-intel writable"),
    ],
    ids=[
        "numpy",
        "a full disk",
        "a full share",
        "SQLite, full",
        "a disk that may only be read",
        "SQLite, only read",
        "SQLite, a folder only read",
    ],
)
def test_a_build_that_the_disk_does_not_take(repo: Repo, monkeypatch: pytest.MonkeyPatch, error: Exception, cure: str) -> None:
    def refuse(*_args: object, **_more: object) -> None:
        raise error

    monkeypatch.setattr("search.segments.np.save", refuse)
    said = _refused()
    assert f"{error}. " in said and f"Next: {cure}, then run `code-intel build`" in said


def test_a_disk_that_spoils_each_graph_is_given_one_for_a_question(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    build(repo.path, _db(repo), incremental=False)
    really, published = RevisionStore.publish, []

    def spoil(store: RevisionStore, staging: Path, sha: str = "") -> Revision:
        published.append(really(store, staging, sha))
        _cut(published[-1].path)
        return published[-1]

    monkeypatch.setattr(RevisionStore, "publish", spoil)
    _cut(graph_dir(_db(repo)))
    asked = CliRunner().invoke(cli, ["callers", "shop/cart.py:total:Function"])
    assert asked.exit_code == 1 and "Run `code-intel build`" in asked.output
    assert len(published) == 1


def test_no_question_reads_a_sound_graph_to_see_that_it_is_one(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """Also where it looks at the code again, for something moved there, and where it ends without an answer because it was asked wrong."""
    build(repo.path, _db(repo), incremental=False)
    assert _callers("shop/cart.py:total") == {"order"}
    repo.write("letter.txt", "nothing that a graph is made of\n")
    monkeypatch.setattr(made_here, "digest_of", lambda file: pytest.fail(f"{file} was read"))
    assert _callers("shop/cart.py:total") == {"order"}
    for wrong in (["pack", "nobody"], ["callers", "nobody"], ["dead", "--language", "klingon"]):
        asked = CliRunner().invoke(cli, wrong)
        assert asked.exit_code in (1, 2) and isinstance(asked.exception, SystemExit), asked.output
    server = create_mcp_server(_db(repo))
    for tool, arguments in (("callers", {}), ("no such tool", {})):
        with pytest.raises(ToolError):
            asyncio.run(server.call_tool(tool, arguments))


QUESTIONS = {
    "callers": [["shop/tax.py:rate"]],
    "changes": [["shop/tax.py:rate"], ["shop/tax.py"], []],
    "dead": [["shop"]],
    "diff-impact": [["HEAD~1"]],
    "explain": [["the", "rate", "of", "the", "tax"]],
    "impact": [["shop/tax.py:rate"]],
    "pack": [["shop/tax.py:rate"]],
    "plan": [["the rate of the tax is wrong"]],
    "pr": [["--base", "HEAD~1", "--head", "HEAD"]],
    "prepush": [["--base", "HEAD~1"]],
    "sites": [["shop/tax.py:rate"]],
    "span": [["tax.rate"]],
    "tests-for": [["shop/tax.py:rate"]],
    "where": [["rate"]],
    "why": [["shop/tax.py:rate"]],
}


@pytest.mark.parametrize("name", QUESTIONS)
def test_a_command_finds_the_project_by_itself(repo: Repo, name: str) -> None:
    """In the project's folder ``--repo`` says nothing new."""
    repo.write("shop/tax.py", SHOP["shop/tax.py"].replace("return 1", "return 2"))
    repo.write("tests/test_tax.py", "from shop.tax import rate\n\n\ndef test_rate():\n    assert rate() == 2\n")
    repo.commit("a higher rate")
    build(repo.path, _db(repo), incremental=False)
    for arguments in QUESTIONS[name]:
        alone, told = (CliRunner().invoke(cli, [name, *arguments, *more]) for more in ([], ["--repo", str(repo.path)]))
        texts = [re.sub(r"[0-9.]+ m?s\b", "", asked.stdout) for asked in (alone, told)]  # without how long it took
        assert texts[0] == texts[1] and alone.exit_code == told.exit_code, alone.output
        assert "Usage:" not in alone.output, alone.output  # the question itself is a right one


@pytest.mark.parametrize("place", ["another project", "a folder of another project", "no project"])
def test_a_project_named_from_another_folder(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, place: str) -> None:
    """Without ``--db`` the graph is that of the project that ``--repo`` names, never one of the folder one stands in."""
    here = tmp_path / "here"
    if place != "no project":
        Repo(here).write("src/cart.py", "def total(x):\n    return x\n")
        Repo(here).commit("another project")
    stands = here / "src" if place == "a folder of another project" else here
    stands.mkdir(exist_ok=True)
    monkeypatch.chdir(stands)
    before = sorted(p for p in here.rglob("*") if ".git" not in p.parts)
    assert _callers("shop/cart.py:total", "--repo", str(repo.path)) == {"order"}
    _saved(repo)
    assert _callers("shop/cart.py:total", "--repo", str(repo.path)) == {"quote"}
    assert sorted(p for p in here.rglob("*") if ".git" not in p.parts) == before
    assert len(list((tmp_path / "cache" / "code-intel" / "graphs").iterdir())) == 1


def test_every_command_that_answers_from_a_graph_asks_the_code_as_it_is() -> None:
    """One that is new, or no question: named here, with the reason."""
    on_the_graph_itself = {"build", "check", "status", "setup"}
    servers = {"serve", "explore"}
    after_their_own_checks = {"docs", "synthesize"}  # these call up_to_date themselves
    asking = {name for name, command in cli.commands.items() if any(p.name == "db" for p in command.params)}
    marked = {name for name, command in cli.commands.items() if hasattr(command.callback, ASKS)}
    assert asking - marked == on_the_graph_itself | servers | after_their_own_checks
    assert {name for name in marked if any(p.name == "repo" for p in cli.commands[name].params)} == QUESTIONS.keys()


# -- servers


def _ask(server: FastMCP, symbol: str) -> str:
    asked = asyncio.run(server.call_tool("callers", {"symbol": f"{symbol}:Function"}))
    blocks = asked[0] if isinstance(asked, tuple) else asked
    return "".join(block.text for block in blocks if isinstance(block, TextContent))


async def _as_a_client(server: FastMCP, symbol: str) -> CallToolResult:
    async with create_connected_server_and_client_session(server._mcp_server) as client:
        return await client.call_tool("callers", {"symbol": f"{symbol}:Function"})


def test_a_server_is_told_the_project_of_a_graph_that_is_not_built_yet(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    served: list[FastMCP] = []
    monkeypatch.setattr(FastMCP, "run", lambda server, transport: served.append(server))
    told = ["--db", str(tmp_path / "kept" / "graph.db"), "--repo", str(repo.path)]
    started = CliRunner().invoke(stdio, told, catch_exceptions=False)
    assert started.exit_code == 0, started.output
    assert "order" in _ask(served[0], "shop/cart.py:total")


@pytest.mark.parametrize("change", [_saved, _committed])
def test_a_server_answers_for_the_code_as_it_is(repo: Repo, change: Callable[[Repo], None]) -> None:
    build(repo.path, _db(repo), incremental=False)
    server = create_mcp_server(_db(repo))
    assert "order" in _ask(server, "shop/cart.py:total")
    change(repo)
    new = "quote" if change is _saved else "gift"
    assert new in _ask(server, "shop/cart.py:total")
    published = RevisionStore(_db(repo).parent).current()
    assert new in _ask(server, "shop/cart.py:total")
    assert RevisionStore(_db(repo).parent).current() == published  # the second question had nothing to update


def test_a_server_says_which_edit_its_answer_lacks(repo: Repo) -> None:
    _with_go_and_rust(repo)
    server = create_mcp_server(_db(repo))
    said = _ask(server, "src/lib.rs:total")
    assert "order" in said and "changed since" not in said
    repo.write("src/lib.rs", NOT_QUICK["src/lib.rs"].replace("order", "bill"))
    published = RevisionStore(_db(repo).parent).current()
    said = _ask(server, "src/lib.rs:total")
    assert "order" in said and "src/lib.rs changed since the graph was built" in said
    refused = asyncio.run(_as_a_client(server, "src/lib.rs:totals"))
    assert refused.isError and (refused.structuredContent or {})["status"] == "not_found"
    [why, lacks] = [block.text for block in refused.content if isinstance(block, TextContent)]
    assert "src/lib.rs:totals" in why and "src/lib.rs changed since the graph was built" in lacks
    assert RevisionStore(_db(repo).parent).current() == published
    _new_caller(repo)
    said = _ask(server, "shop/cart.py:total")
    assert "gift" in said and "src/lib.rs changed since the graph was built" in said
    build(repo.path, _db(repo), incremental=True)
    said = _ask(server, "src/lib.rs:total")
    assert "bill" in said and "changed since" not in said


def test_the_explorer_answers_for_the_code_as_it_is(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    query = {"name": "query", "arguments": {"query": "quote"}}
    with TestClient(create_serve_app(_db(repo)), base_url="http://localhost") as client:
        _saved(repo)
        said = client.post("/api/mcp", json={"method": "tools/call", "params": query}).text
    assert "quote" in said


def _from_an_older_version(project: Path, db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with monkeypatch.context() as before:
        before.setattr("code_intel.__version__", "0.0.1")
        build(project, db, incremental=False)
    kept = pickle.dumps((load(db), SymbolTable()))  # beside the database, as those versions did
    (graph_dir(db) / "graph.pickle").write_bytes(kept)
    (graph_dir(db) / "graph.db").write_bytes(b"KUZU and more")


def test_a_server_starts_with_the_graph_of_an_older_version(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Whoever installs a new version has one. The first question builds it again, also for a project that the user has to name."""
    _from_an_older_version(repo.path, _db(repo), monkeypatch)
    server = create_mcp_server(_db(repo))
    assert "callers" in {tool.name for tool in asyncio.run(server.list_tools())}
    assert "order" in _ask(server, "shop/cart.py:total")

    kept = tmp_path / "kept" / "graph.db"
    _from_an_older_version(repo.path, kept, monkeypatch)
    monkeypatch.chdir(tmp_path)
    shutil.move(repo.path, tmp_path / "there")
    assert "order" in _ask(create_mcp_server(kept, repo_path=tmp_path / "there"), "shop/cart.py:total")


@pytest.mark.parametrize("why", ["its project is not here", "its project is no repository any more", "a revision is named by its path"])
def test_a_graph_of_an_older_version_that_nothing_can_build_again(
    repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """A server in a container has the graph of its project and not the project. After an upgrade it answers from that graph."""
    kept = tmp_path / "kept" / "graph.db"
    _from_an_older_version(repo.path, kept, monkeypatch)
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    (graph_dir(kept) / "hot_graph.json").write_text("{}")
    asked = graph_dir(kept) / "graph.db" if "revision" in why else kept
    if "here" in why:
        shutil.move(repo.path, tmp_path / "gone")
        monkeypatch.chdir(tmp_path)
    elif "repository" in why:
        shutil.move(repo.path / ".git", tmp_path / "gone")
    before = {file: file.read_bytes() for file in kept.parent.rglob("*") if file.is_file()}
    for _ in range(2):
        assert _callers("shop/cart.py:total", "--db", str(asked)) == {"order"}
    server = create_mcp_server(asked)
    assert "order" in _ask(server, "shop/cart.py:total")
    found = asyncio.run(server.call_tool("search", {"query": "old_rate"}))  # its search index comes along
    assert "shop/tax.py" in str(found)
    with TestClient(create_serve_app(asked), base_url="http://localhost") as page:
        said = page.post("/api/mcp", json={"method": "tools/call", "params": {"name": "drawing", "arguments": {}}}).json()
    assert json.loads(said["result"]["content"][0]["text"])["kinds"]["function"] > 2
    assert not list(cache.rglob("hot_graph.json"))
    assert {file: file.read_bytes() for file in kept.parent.rglob("*") if file.is_file()} == before


def _exports(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, most: int = 5) -> list[Path]:
    """The graph's own folders of up to five commits, each with another caller: three from an older version, two of this one. The
    project is gone then."""
    exports = []
    for number in range(most):
        repo.write("shop/order.py", SHOP["shop/order.py"].replace("def order", f"def order{number}"))
        repo.commit(str(number))
        db = tmp_path / str(number) / "graph.db"
        if number < 3:
            _from_an_older_version(repo.path, db, monkeypatch)
        else:
            build(repo.path, db, incremental=False)
        exports.append(graph_dir(db))
    shutil.move(repo.path, tmp_path / "gone")
    monkeypatch.chdir(tmp_path)
    return exports


def test_graphs_that_replace_each_other_in_one_place(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Who serves a graph replaces it by the next one: the same names, and from an archive also the same times. A command and the
    server that runs answer from the one that is there, and of what was read from the older ones the last stay, as after a build."""
    exports, served, graphs, server = _exports(repo, tmp_path, monkeypatch), tmp_path / "served", tmp_path / "cache/code-intel/graphs", None
    for number in (0, 1, 2, 0, 1, 3, 4, 3, 0):
        shutil.rmtree(served, ignore_errors=True)
        shutil.copytree(exports[number], served)
        for file in served.rglob("*"):
            os.utime(file, (0, 0))
        server = server or create_mcp_server(served / "graph.db")
        assert _callers("shop/cart.py:total", "--db", str(served / "graph.db")) == {f"order{number}"}
        assert re.findall(r"^\d+\. (order\d)", _ask(server, "shop/cart.py:total"), re.M) == [f"order{number}"]
        [folder] = graphs.iterdir()
        assert len(RevisionStore(folder).revisions()) <= DEFAULT_KEEP
    (exports[0] / "graph.pickle").write_bytes(b"damaged")
    shutil.rmtree(served)
    shutil.copytree(exports[0], served)
    asked = CliRunner().invoke(cli, ["callers", "total", "--db", str(served / "graph.db")])
    assert asked.exit_code == 1 and "holds no graph that this version of code-intel can read" in asked.output


def test_of_a_folder_only_what_a_build_wrote_is_read_over(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A graph can lie in a folder of the user's, with other things in it."""
    [export], served, graphs = _exports(repo, tmp_path, monkeypatch, 1), tmp_path / "served", tmp_path / "cache/code-intel/graphs"
    shutil.copytree(export, served)
    (served / "drawings.parts").mkdir()
    for name in ("sketches.json", "drawings.parts/sketch.txt", "letter.txt"):
        (served / name).write_text("mine")
    for _ in range(2):
        assert _callers("shop/cart.py:total", "--db", str(served / "graph.db")) == {"order0"}
        (served / "sketches.json").write_text("changed")
    [folder] = graphs.iterdir()
    [revision] = RevisionStore(folder).revisions()
    there = {str(path.relative_to(export)) for path in export.rglob("*") if path.name != NOTE}  # it is of the very folder where it lies
    assert {str(path.relative_to(folder / "graphs" / revision)) for path in (folder / "graphs" / revision).rglob("*")} == there


def test_what_was_read_from_an_older_version_goes_when_that_graph_does(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    held = []
    for name in ("one", "two"):
        kept = tmp_path / name / "graph.db"
        _from_an_older_version(repo.path, kept, monkeypatch)
        shutil.move(repo.path, tmp_path / "away")
        assert _callers("shop/cart.py:total", "--db", str(kept)) == {"order"}
        shutil.move(tmp_path / "away", repo.path)
        held.append({folder.name for folder in (tmp_path / "cache" / "code-intel" / "graphs").iterdir()})
        shutil.rmtree(kept.parent)
    assert [len(names) for names in held] == [1, 1] and held[0] != held[1]


def test_a_database_of_an_older_version_alone_is_named(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only the database that it no longer has could read that file: what else a build writes is not there."""
    kept = tmp_path / "kept" / "graph.db"
    _from_an_older_version(repo.path, kept, monkeypatch)
    (graph_dir(kept) / "graph.pickle").unlink()
    shutil.move(repo.path, tmp_path / "gone")
    monkeypatch.chdir(tmp_path)
    asked = CliRunner().invoke(cli, ["callers", "total", "--db", str(kept)])
    assert asked.exit_code == 1 and "holds no graph that this version of code-intel can read" in asked.output
    with pytest.raises(UnreadableDatabase):
        create_mcp_server(kept)


@pytest.mark.parametrize("pages", [0, 1], ids=["from its start", "behind its first page"])
def test_a_server_starts_with_a_damaged_graph(repo: Repo, pages: int) -> None:
    """The first question mends it, and nobody takes it for a graph without symbols."""
    build(repo.path, _db(repo), incremental=False)
    before, file = _ask(create_mcp_server(_db(repo)), "shop/cart.py:total"), graph_dir(_db(repo)) / "graph.db"
    assert "order" in before
    _by_the_disk("graph.db", pages * int.from_bytes(file.read_bytes()[16:18], "big"))(file.parent)
    server = create_mcp_server(_db(repo))
    assert "callers" in {tool.name for tool in asyncio.run(server.list_tools())}
    assert _ask(server, "shop/cart.py:total") == before
    _cut(graph_dir(_db(repo)))
    with TestClient(create_serve_app(_db(repo)), base_url="http://localhost") as page:
        said = page.post("/api/mcp", json={"method": "tools/call", "params": {"name": "query", "arguments": {"query": "total"}}}).json()
    assert "shop/cart.py:total" in said["result"]["content"][0]["text"]


@pytest.mark.parametrize("older", [True, False], ids=["over an older one", "the first one"])
def test_a_graph_that_is_published_while_a_server_starts(repo: Repo, monkeypatch: pytest.MonkeyPatch, older: bool) -> None:
    if older:
        _from_an_older_version(repo.path, _db(repo), monkeypatch)
    make = app._empty_graph

    def while_a_build_ends(load: Callable[[Path, str | None], GraphState]) -> GraphState:
        build(repo.path, _db(repo), incremental=False)
        return make(load)

    monkeypatch.setattr(app, "_empty_graph", while_a_build_ends)
    assert "order" in _ask(create_mcp_server(_db(repo)), "shop/cart.py:total")


@pytest.mark.parametrize("shared", [False, True], ids=["each with its own state", "from when they shared one"])
def test_two_servers_on_graphs_in_one_folder(tmp_path: Path, shared: bool) -> None:
    """Each stays with its own project while the other one is updated."""
    projects, folder = _two(tmp_path), tmp_path / "graphs"
    for name, project in projects.items():
        build(project.path, folder / f"{name}.db", incremental=False)
    if shared:
        as_it_was(folder, "one.db", "two.db")
    servers = {name: create_mcp_server(folder / f"{name}.db") for name in projects}
    known = {name: [f"{name}_a"] for name in projects}
    for turn, name in enumerate(("two", "one", "two")):
        _calls_more(projects[name], f"{name}_b{turn}")
        known[name].append(f"{name}_b{turn}")
        for each, server in servers.items():
            answer = _ask(server, "lib.py:base")
            assert all(caller in answer for caller in known[each]) and not any(
                caller in answer for other in known if other != each for caller in known[other]
            )


def test_a_server_whose_graph_may_not_be_written_follows_the_one_in_the_cache(repo: Repo, tmp_path: Path) -> None:
    build(repo.path, _db(repo), incremental=False)
    state = _db(repo).parent
    state.rename(tmp_path / "elsewhere")
    state.symlink_to(tmp_path / "elsewhere")
    server = create_mcp_server(_db(repo))
    _saved(repo)
    assert "quote" in _ask(server, "shop/cart.py:total")
    _new_caller(repo)
    _git(repo, "add", "-A")
    assert "gift" in _ask(server, "shop/cart.py:total")


def test_questions_that_come_together_are_compared_once(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    compared, begun, go_on = [], threading.Event(), threading.Event()

    def compare(*asked: Any, **more: Any) -> Path:
        compared.append(more["apart"])
        begun.set()
        assert go_on.wait(30)
        return up_to_date(*asked, **more)

    server = create_mcp_server(_db(repo), now=compare)
    assert isinstance(server, FollowingFastMCP)
    first = threading.Thread(target=server.graph_follower.ask)
    first.start()
    assert begun.wait(30)
    later = [threading.Thread(target=server.graph_follower.ask) for _ in range(5)]  # the first comparison may have missed an edit
    for thread in later:
        thread.start()
    time.sleep(0.2)  # they wait by now; one that came later only shares less
    go_on.set()
    for thread in [first, *later]:
        thread.join(60)
    assert compared == [True, True]


def test_a_server_starts_in_a_project_without_a_graph(repo: Repo) -> None:
    """As in a new worktree, where the settings of the agent are in git and the graph is not."""
    server = create_mcp_server(_db(repo))
    assert "callers" in {tool.name for tool in asyncio.run(server.list_tools())}
    assert "order" in _ask(server, "shop/cart.py:total")
    _saved(repo)
    assert "quote" in _ask(server, "shop/cart.py:total")
    assert not _db(repo).parent.exists()


def test_the_stdio_server_starts_there_too_and_says_nothing_but_answers(repo: Repo) -> None:
    start = [sys.executable, "-m", "code_intel.mcp.server"]
    env = os.environ | {"PYTHONPATH": str(Path(__file__).parents[2])}
    talk = [
        {
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}},
        },
        {"method": "notifications/initialized"},
        {"id": 2, "method": "tools/call", "params": {"name": "callers", "arguments": {"symbol": "shop/cart.py:total:Function"}}},
    ]
    with subprocess.Popen(start, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env) as server:
        assert server.stdin and server.stdout
        for message in talk:
            server.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            server.stdin.flush()
        said = [json.loads(server.stdout.readline()) for _ in range(2)]  # each line is an answer, none is the build's
        server.stdin.close()
    assert [message["id"] for message in said] == [1, 2] and "order" in json.dumps(said[1]["result"])


def test_a_server_is_told_where_the_project_is_now(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    db = tmp_path / "kept" / "graph.db"
    build(repo.path, db, incremental=False)
    monkeypatch.chdir(tmp_path)
    there = Repo(Path(shutil.move(repo.path, tmp_path / "there")))
    server = create_mcp_server(db, repo_path=there.path)
    _saved(there)
    assert "quote" in _ask(server, "shop/cart.py:total")


def test_an_update_that_fails_is_told_and_no_older_answer_given(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    build(repo.path, _db(repo), incremental=False)
    server = create_mcp_server(_db(repo))
    _saved(repo)
    real = subprocess.run

    def fail(command: list[str], **options: object) -> object:
        if command[0] == sys.executable:
            return subprocess.CompletedProcess(command, 1, "", "Error: No space left on device")
        return real(command, **options)  # type: ignore[call-overload]

    monkeypatch.setattr("code_intel.freshness.ask.subprocess.run", fail)
    with pytest.raises(Exception, match="No space left on device"):
        _ask(server, "shop/cart.py:total")


def test_the_list_of_tools_is_no_question(repo: Repo) -> None:
    build(repo.path, _db(repo), incremental=False)
    server = create_mcp_server(_db(repo), now=lambda *_args, **_options: pytest.fail("no question was asked"))
    assert "callers" in {tool.name for tool in asyncio.run(server.list_tools())}
