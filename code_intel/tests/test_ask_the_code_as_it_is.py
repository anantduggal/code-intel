"""Nobody builds here after the first graph: a question finds the code as it is by itself."""

from __future__ import annotations

import asyncio
import json
import os
import pickle
import re
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult, TextContent

import code_intel
from code_intel.cli import cli
from code_intel.db import UnreadableDatabase
from code_intel.explorer import app
from code_intel.explorer.app import create_mcp_server, create_serve_app
from code_intel.freshness import ask
from code_intel.freshness.ask import ASKS, up_to_date
from code_intel.freshness.revisions import DEFAULT_KEEP, RevisionStore, graph_dir, resolve_graph
from code_intel.freshness.seen import NOTE
from code_intel.mcp.graph_state import FollowingFastMCP, GraphState
from code_intel.mcp.stdio_server import cli as stdio
from code_intel.tests.differential import Repo, as_it_was, build, load, load_search, stored_db_diff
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
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo = Repo(tmp_path / "repo")
    for path, text in SHOP.items():
        repo.write(path, text)
    repo.write(".gitignore", ".code-intel/\n")
    repo.commit("shop")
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
    """Only a build by hand puts it right, and nobody takes it for a graph without symbols."""
    build(repo.path, _db(repo), incremental=False)
    file = graph_dir(_db(repo)) / "graph.db"
    whole = file.read_bytes()
    keep = pages * int.from_bytes(whole[16:18], "big")
    file.write_bytes(whole[:keep] + bytes(len(whole) - keep))
    server = create_mcp_server(_db(repo))
    with pytest.raises(RuntimeError, match="Run `code-intel build`"):
        _ask(server, "shop/cart.py:total")
    with TestClient(create_serve_app(_db(repo)), base_url="http://localhost") as page:
        said = page.post("/api/mcp", json={"method": "tools/call", "params": {"name": "query", "arguments": {"query": "total"}}}).json()
    assert "Run `code-intel build`" in said["error"]["message"]
    build(repo.path, _db(repo), incremental=False)
    assert "order" in _ask(server, "shop/cart.py:total")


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
