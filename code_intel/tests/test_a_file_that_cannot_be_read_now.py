"""In the middle of an edit a file has a syntax error. The answers have it as it was when it could be read last, and say so."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.commands import cli as commands
from code_intel.freshness import current
from code_intel.freshness.ask import up_to_date
from code_intel.tests.differential import Repo, build, stored_db_diff

A = "from shop.b import far\n\n\ndef near(a):\n    return far(a)\n"
B = "def far(a):\n    return a\n\n\ndef old():\n    return 0\n"
USER = "from shop.a import near\n\n\ndef user():\n    return near(1)\n"
#: ``main.py`` mounts the routes of another file, so their paths come from it.
MAIN = 'from fastapi import FastAPI\n\nfrom shop.routes import router\n\napp = FastAPI()\napp.include_router(router, prefix="/v1")\n'
ROUTES = 'from fastapi import APIRouter\n\nrouter = APIRouter()\n\n\n@router.get("/items")\ndef items():\n    return []\n'


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    repo = Repo(tmp_path / "repo")
    files = {"a": A, "b": B, "user": USER, "main": MAIN, "routes": ROUTES, **{f"pad{n}": f"pad = {n}\n" for n in range(9)}}
    for name, text in files.items():
        repo.write(f"shop/{name}.py", text)
    repo.write(".gitignore", ".code-intel/\n")
    repo.commit("shop")
    monkeypatch.chdir(repo.path)
    build(repo.path, _db(repo), incremental=False)
    return repo


def _db(repo: Repo) -> Path:
    return repo.path / ".code-intel/graph.db"


def _callers(name: str) -> tuple[set[str], str]:
    """Who calls it, and what is said beside the answer."""
    asked = CliRunner().invoke(commands, ["callers", name, "--json"], catch_exceptions=False)
    assert asked.exit_code == 0, asked.output
    return {row["name"] for row in json.loads(asked.stdout)["callers"]}, asked.stderr


def _break(repo: Repo, name: str) -> None:
    repo.write(f"shop/{name}.py", "def broken(:\n\n\n" + (repo.path / f"shop/{name}.py").read_text())


def _equals_a_fresh_build(repo: Repo, tmp_path: Path) -> None:
    build(repo.path, tmp_path / "fresh/graph.db", incremental=False)
    assert not stored_db_diff(up_to_date(_db(repo)), tmp_path / "fresh/graph.db")


def test_its_functions_and_calls_stay_until_it_can_be_read_again(repo: Repo, tmp_path: Path) -> None:
    before = up_to_date(_db(repo))
    _break(repo, "a")
    for name, caller in {"near": "user", "far": "near"}.items():
        found, said = _callers(name)
        assert found == {caller}
        assert "shop/a.py cannot be read now, line 1 has a syntax error" in said and "line numbers of then" in said
    assert up_to_date(_db(repo)) == before  # nothing was built
    repo.write("shop/a.py", A.replace("near", "nearer"))
    repo.write("shop/user.py", USER.replace("near", "nearer"))
    found, said = _callers("far")
    assert found == {"nearer"} and "cannot be read" not in said
    _equals_a_fresh_build(repo, tmp_path)


def test_other_files_change_meanwhile(repo: Repo, tmp_path: Path) -> None:
    """The text that counts is the last one that could be read, also when nobody committed it."""
    repo.write("shop/a.py", A + "\n\ndef added(a):\n    return far(a)\n")
    assert _callers("far")[0] == {"near", "added"}
    _break(repo, "a")
    _break(repo, "main")
    repo.write("shop/b.py", "\n\n" + B.replace("def old():\n    return 0\n", "def new():\n    return far(1)\n"))
    repo.write("shop/routes.py", ROUTES.replace("items", "goods"))
    found, said = _callers("far")
    assert found == {"near", "added", "new"} and "shop/a.py" in said and "shop/main.py" in said
    repo_as_read, kept = Repo(tmp_path / "as_read"), up_to_date(_db(repo))
    for file in sorted((repo.path / "shop").glob("*.py")):
        repo_as_read.write(f"shop/{file.name}", file.read_text().removeprefix("def broken(:\n\n\n"))
    repo_as_read.write(".gitignore", ".code-intel/\n")
    repo_as_read.commit("as it could be read last")
    build(repo_as_read.path, tmp_path / "fresh/graph.db", incremental=False)
    assert _links(kept) == _links(tmp_path / "fresh/graph.db")  # the routes under /v1 and the lines too, and no ghost of old()


def test_it_stays_when_it_was_committed_like_that(repo: Repo) -> None:
    _break(repo, "a")
    repo.commit("not finished")
    for n in range(3):
        repo.write("shop/b.py", B + f"\n\ndef more{n}():\n    return 1\n")
        found, said = _callers("far")
        assert found == {"near"} and "shop/a.py cannot be read now" in said


def _links(db: Path) -> set[tuple[str, str, str, str]]:
    from code_intel.tests.differential import load

    graph = load(db)
    return {
        (e.source_id, e.target_id, e.type.value, json.dumps(e.metadata, sort_keys=True))
        for e in graph.iter_edges()
        if e.type.value != "COUPLED_WITH"
    }


def test_one_that_could_never_be_read_is_named(repo: Repo) -> None:
    repo.write("shop/new.py", "from shop.b import old\n\n\ndef caller(:\n    return old()\n")
    found, said = _callers("old")
    assert found == set() and "shop/new.py cannot be read, line 4 has a syntax error: nothing of it is in the answer" in said
    build(repo.path, _db(repo), incremental=False)  # a build by hand has read it, too
    assert "shop/new.py cannot be read, line 4" in _callers("old")[1]
    repo.commit("test data")
    assert "cannot be read" not in _callers("old")[1]
    repo.write("shop/a.py", A + "\n\ndef added():\n    return 1\n")
    assert ["cannot be read" in _callers("old")[1] for _ in range(2)] == [False, False]
    (repo.path / "shop/new.py").unlink()
    assert _callers("old")[0] == set()


OF_AN_OLD_PYTHON = "import asyncio\n\n\ndef go(loop):\n    return asyncio.async(loop)\n"
A_USE = "\n\ndef more():\n    from shop.b import old\n\n    return old()\n"


def _is_not_compared_again(monkeypatch: pytest.MonkeyPatch, said: str = "shop/loop.py cannot be read, line 5") -> None:
    """And each answer names the file."""
    with monkeypatch.context() as nothing:
        nothing.setattr(current, "matching_revision", lambda *_args, **_more: pytest.fail("compared again"))
        assert said in _callers("old")[1]


@pytest.mark.parametrize("too_much", [False, True], ids=["an update", "too much for an update"])
@pytest.mark.parametrize(
    ("before", "after"),
    [(OF_AN_OLD_PYTHON, OF_AN_OLD_PYTHON + A_USE), (OF_AN_OLD_PYTHON + A_USE, OF_AN_OLD_PYTHON), (None, OF_AN_OLD_PYTHON + A_USE)],
    ids=["a use comes", "a use goes", "a new file"],
)
def test_the_names_in_one_that_could_never_be_read_keep_a_function_from_being_dead(
    repo: Repo, tmp_path: Path, before: str | None, after: str, too_much: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Python 3.7 made a keyword of `async`. A build finds no function in such a file, and all the same the names that stand there."""
    if before is not None:
        repo.write("shop/loop.py", before)
        build(repo.path, _db(repo), incremental=False)
    repo.write("shop/loop.py", after)
    for number in range(9 if too_much else 0):
        repo.write(f"shop/pad{number}.py", f"pad = -{number}\n")
    assert ("falling back to full build" in build(repo.path, _db(repo), incremental=True)) == too_much
    dead = CliRunner().invoke(commands, ["dead", "shop/b.py"], catch_exceptions=False).stdout
    assert ("old" in dead) == (A_USE not in after)
    _is_not_compared_again(monkeypatch)
    _equals_a_fresh_build(repo, tmp_path)


def test_an_edit_of_one_that_could_never_be_read_is_taken_once_and_told_each_time(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    for text in (OF_AN_OLD_PYTHON, OF_AN_OLD_PYTHON + A_USE):
        repo.write("shop/loop.py", text)
        found, said = _callers("old")
        assert found == set() and "shop/loop.py cannot be read, line 5" in said
        _is_not_compared_again(monkeypatch)
    repo.write("shop/loop.py", OF_AN_OLD_PYTHON.replace("async(", "ensure_future(") + A_USE)
    found, said = _callers("old")
    assert found == {"more"} and "cannot be read" not in said


def test_one_that_git_begins_to_hold_is_new_whatever_was_noted_of_it(repo: Repo, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An import led to it while git ignored it. No build has read it as source, so no answer has it as it was before."""
    repo.write(".gitignore", ".code-intel/\nshop/loop.py\n")
    repo.write("shop/__init__.py", "")
    repo.write("shop/c.py", "from shop import loop\n")
    repo.write("shop/loop.py", OF_AN_OLD_PYTHON + A_USE)
    build(repo.path, _db(repo), incremental=False)
    repo.git("add", "-f", "shop/loop.py")
    asked = CliRunner().invoke(commands, ["dead", "shop/b.py"], catch_exceptions=False)
    assert "old" not in asked.stdout and "shop/loop.py cannot be read, line 5" in asked.stderr
    _is_not_compared_again(monkeypatch)
    _equals_a_fresh_build(repo, tmp_path)


def test_an_edit_that_is_left_to_the_next_build_is_compared_once(repo: Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """Beside Java no question waits for other package folders, also where nobody could read the setup.py before."""
    setup = "from setuptools import setup\nx.async(1)\nsetup(name='shop', packages=['shop'])\n"
    repo.write("setup.py", setup)
    repo.write("src/One.java", "class One {\n  int one() { return 1; }\n}\n")
    build(repo.path, _db(repo), incremental=False)
    repo.write("setup.py", setup.replace("x.async(1)\n", "").replace("packages=['shop']", "packages=['lib'], package_dir={'': 'src'}"))
    assert "setup.py" in _callers("old")[1]
    _is_not_compared_again(monkeypatch, "setup.py")


def test_a_new_one_is_named_at_once_where_the_next_build_brings_it_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Of several repositories with Java in one a question brings no edit in."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    api, till = Repo(tmp_path / "ws/api"), Repo(tmp_path / "ws/till")
    api.write("shop/b.py", B)
    till.write("One.java", "class One {\n  int one() { return 1; }\n}\n")
    for repo in (api, till):
        repo.commit("start")
    (tmp_path / "ws/.code-intel.toml").write_text("".join(f'[[repos]]\nname = "{name}"\npath = "{name}"\n' for name in ("api", "till")))
    monkeypatch.chdir(tmp_path / "ws")
    build(tmp_path / "ws", tmp_path / "ws/.code-intel/graph.db", incremental=False)
    api.write("shop/loop.py", OF_AN_OLD_PYTHON)
    assert "api/shop/loop.py cannot be read, line 5" in _callers("old")[1]
    _is_not_compared_again(monkeypatch, "api/shop/loop.py cannot be read, line 5")


def test_what_is_said_is_of_the_graph_that_answers(repo: Repo) -> None:
    """The project's own graph, which nobody may write, had the file; the user's, made while it was away, has not."""
    setup = "from setuptools import setup\n\nsetup(name='shop', packages=['shop'])\n"
    repo.write("setup.py", setup)
    repo.commit("a setup.py")
    build(repo.path, _db(repo), incremental=False)
    shut = [_db(repo).parent, *(path for path in _db(repo).parent.rglob("*") if path.is_dir())]
    for folder in shut:
        folder.chmod(0o555)
    try:
        (repo.path / "setup.py").unlink()
        repo.write("One.java", "class One {\n  int one() { return 1; }\n}\n")
        assert _callers("far")[0] == {"near"}
        repo.write("setup.py", "x = (\n" + setup)
        _, said = _callers("far")
        assert "setup.py changed since the graph was built" in said and "as it was before" not in said
    finally:
        for folder in shut:
            folder.chmod(0o755)


def test_what_only_it_calls_is_not_dead(repo: Repo) -> None:
    repo.write("shop/run.py", 'from shop.a import near\n\nif __name__ == "__main__":\n    near(1)\n')

    def dead() -> tuple[object, str]:
        asked = CliRunner().invoke(commands, ["dead", "shop/a.py", "--json"], catch_exceptions=False)
        return json.loads(asked.stdout), asked.stderr

    before, _ = dead()
    _break(repo, "run")
    repo.write("shop/b.py", B + "\n\ndef more():\n    return 1\n")
    after, said = dead()
    assert after == before and "shop/run.py cannot be read now" in said


def test_a_program_without_an_ending_is_held_like_any_other(repo: Repo) -> None:
    """And no longer once its first line names another program: it is no Python then, and not one that is half written."""
    program = "#!/usr/bin/env python3\nfrom shop.b import old\n\n\ndef ship():\n    return old()\n"
    repo.write("bin/ship", program)
    repo.commit("a program")
    build(repo.path, _db(repo), incremental=False)
    repo.write("bin/ship", program.replace("def ship():", "def ship(:"))
    repo.write("bin/new", program.replace("def ship():", "def new(:"))
    for _ in range(2):  # and after a build by hand that starts from a graph
        found, said = _callers("old")
        assert found == {"ship"} and "bin/ship cannot be read now, line 5 has a syntax error" in said
        assert "bin/new cannot be read, line 5 has a syntax error: nothing of it is in the answer" in said
        build(repo.path, _db(repo), incremental=True)
    repo.write("bin/ship", "#!/bin/sh\nif true; then echo ship; fi\n")
    repo.write("bin/new", "#!/bin/sh\nif true; then echo new; fi\n")
    build(repo.path, _db(repo), incremental=True)
    found, said = _callers("old")
    assert found == set() and "cannot be read" not in said


NEAR = "import { far } from './b'\n\nexport function near(a: number) {\n  return far(a)\n}\n"
#: Valid, and the grammar of tree-sitter knows no ``out``.
ODD = "\nexport interface Box<out T> {\n  get(): T\n}\n"


@pytest.fixture
def web(repo: Repo) -> Repo:
    for name, text in {
        "a": NEAR,
        "b": "export function far(a: number) {\n  return a\n}\n",
        "odd": NEAR.replace("near", "nearby") + ODD,
    }.items():
        repo.write(f"web/{name}.ts", text)
    repo.write("web/user.ts", "import { near } from './a'\n\nexport function user() {\n  return near(1)\n}\n")
    repo.commit("web")
    build(repo.path, _db(repo), incremental=False)
    return repo


def _above(repo: Repo, path: str, line: str, before: str) -> None:
    text = (repo.path / path).read_text()
    repo.write(path, text.replace(before, f"{line}\n\n{before}"))


def test_a_half_written_line_takes_nothing_else_of_its_file(web: Repo, tmp_path: Path) -> None:
    """In a language whose parser goes on after an error. Also in a file that the grammar never reads whole, and after an edit that nobody
    committed."""
    web.write("web/a.ts", NEAR + "\nexport function added() {\n  return near(2)\n}\n")
    assert _callers("web/a.ts:near:Function")[0] == {"user", "added"}
    _above(web, "web/a.ts", "if (a) {", "export function near")
    _above(web, "web/odd.ts", "function broken( {", "export function nearby")
    web.write("shop/b.py", B + "\n\ndef more():\n    return 1\n")
    for name, callers in {"web/a.ts:near:Function": {"user", "added"}, "web/b.ts:far:Function": {"near", "nearby"}}.items():
        found, said = _callers(name)
        assert found == callers and "web/a.ts cannot be read now, line 3" in said and "web/odd.ts cannot be read now, line 3" in said
    web.write("web/a.ts", NEAR)
    web.write("web/odd.ts", NEAR.replace("near", "nearby") + ODD)
    _equals_a_fresh_build(web, tmp_path)


def test_an_error_that_takes_nothing_away_holds_nothing_up(web: Repo) -> None:
    web.write("web/a.ts", NEAR + ODD + "\nexport function later() {\n  return far(2)\n}\n")
    found, said = _callers("web/b.ts:far:Function")
    assert found == {"near", "nearby", "later"} and "cannot be read" not in said


def test_an_error_that_was_there_before_is_nothing_half_written(web: Repo) -> None:
    """The whole edit of a file that the grammar never reads whole counts at once, also where the old line still stands in a remark."""
    web.write("web/odd.ts", NEAR.replace("near", "nearby").replace("return far(a)", "// return far(a)\n  return a") + ODD)
    found, said = _callers("web/b.ts:far:Function")
    assert found == {"near"} and "cannot be read" not in said


SVELTE = """<script lang="ts">
  import { far } from "./b"
  let n = $state(0)
  function first() {
    return far(1)
  }
  function second() {
    return first()
  }
</script>

<h1>Shop {n}</h1>
{#if n > 1}
  <p>{second()}</p>
{/if}
<button onclick={() => far(n)}>Far</button>
<button on:click={() => first()}>First</button>
"""
VUE = """<template>
  <h1>Shop {{ n }}</h1>
  <p v-if="n > 1">{{ second() }}</p>
  <button @click="far(2)">Far</button>
  <button @click="() => first()">First</button>
</template>

<script setup lang="ts">
import { far } from "./b"
const n = 1
function first() {
  return far(1)
}
function second() {
  return first()
}
</script>
"""
# a page, an edit of its markup that is fine, and one of a button that is still being typed
PAGES = {
    "svelte": (
        SVELTE,
        ("<button on:click={() => first()}>First</button>\n", ""),
        ("<button on:click", "<button onclick={() => second(}>Second</button>\n<button on:click"),
    ),
    "vue": (
        VUE,
        ("  <h1>", '  <img src="a.png">\n  <h1>'),
        ('  <button @click="() =>', '  <button @click="second(">Second</button>\n  <button @click="() =>'),
    ),
}


@pytest.fixture(params=PAGES)
def page(web: Repo, request: pytest.FixtureRequest) -> tuple[Repo, str, str, tuple[str, str], tuple[str, str]]:
    """A page with a script, built: the project, its path, its text, and two edits."""
    text, fine, typed = PAGES[request.param]
    web.write(f"web/page.{request.param}", text)
    web.commit("page")
    build(web.path, _db(web), incremental=False)
    return web, f"web/page.{request.param}", text, fine, typed


_Page = tuple[Repo, str, str, tuple[str, str], tuple[str, str]]


def test_a_page_with_a_script_is_read_as_the_build_reads_it(page: _Page, tmp_path: Path) -> None:
    """Its markup is no code that a parser of TypeScript could read, and nothing of it is half written."""
    web, path, text, fine, _ = page
    assert text.count(fine[0]) == 1
    web.write(path, text.replace(*fine))
    found, said = _callers(f"{path}:second:Function")
    assert found == {"page"} and "cannot be read" not in said
    _equals_a_fresh_build(web, tmp_path)


def test_a_half_written_page_is_told(page: _Page) -> None:
    web, path, text, *_ = page
    web.write(path, text.replace("function first() {", "function third() {\n  if (far(3)) {\n\nfunction first() {"))
    found, said = _callers(f"{path}:first:Function")
    assert {"second"} <= found and f"{path} cannot be read now, line" in said


def test_a_button_that_is_being_typed_takes_no_other_one_away(page: _Page) -> None:
    web, path, text, _, typed = page
    assert text.count(typed[0]) == 1
    web.write(path, text.replace(*typed))
    found, said = _callers(f"{path}:first:Function")
    assert found == {"page", "second"} and "cannot be read" not in said


def test_a_build_by_hand_that_starts_from_a_graph_does_so_too(repo: Repo) -> None:
    """The way of a language whose edits no question waits for."""
    repo.write("go.mod", "module example.com/shop\n\ngo 1.22\n")
    repo.write("a.go", "package shop\n\nfunc near(a int) int { return far(a) }\n")
    repo.write("b.go", "package shop\n\nfunc far(a int) int { return a }\n")
    build(repo.path, _db(repo), incremental=False)
    _above(repo, "a.go", "type Box struct {", "func near")
    assert "a.go cannot be read now, line " in build(repo.path, _db(repo), incremental=True)
    assert _callers("b.go:far:Function")[0] == {"near"}
