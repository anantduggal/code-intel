"""A project gets its first TypeScript: a question and an update know it, before it is committed and before git holds it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.freshness.ask import up_to_date
from code_intel.freshness.revisions import graph_dir, resolve_graph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo

VUE = "<script setup>\nfunction price(a) {\n  return a\n}\nfunction total() {\n  return price(1)\n}\n</script>\n"
FIRST = {
    "price.ts": "export function price(a: number) {\n  return a\n}\n",
    "price.js": "export function price(a) {\n  return a\n}\n",
    "web/Price.vue": VUE,
    "bin/price": "#!/usr/bin/env node\nfunction price(a) {\n  return a\n}\nprice(1)\n",
}


def _build(repo: Repo, *more: str) -> str:
    """What the build did: ``full``, ``incremental``, or ``current`` where there was nothing to do."""
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(repo.path / ".code-intel/graph.db"), "--json", *more])
    assert done.exit_code == 0, done.output
    return json.loads(done.stdout[done.stdout.index("{") :])["mode"]


def _names(repo: Repo) -> set[str]:
    return {node.name for node in load_graph(graph_dir(repo.path / ".code-intel/graph.db")).iter_nodes()}


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    made = Repo(tmp_path / "shop")
    made.write(".gitignore", ".code-intel/\n")
    made.write("rate.py", "def rate():\n    return 1\n")
    made.commit("a shop")
    return made


@pytest.mark.parametrize("added", [True, False], ids=["added to git", "not added"])
@pytest.mark.parametrize("how", ["a question", "--incremental"])
@pytest.mark.parametrize("name", FIRST)
def test_the_first_file_is_in_the_graph(repo: Repo, name: str, how: str, added: bool) -> None:
    _build(repo)
    repo.write(name, FIRST[name])
    if added:
        repo.git("add", name)
    if how == "a question":
        up_to_date(repo.path / ".code-intel/graph.db")
    else:
        _build(repo, how)
    assert {"rate", "price"} <= _names(repo)
    assert name != "web/Price.vue" or "total" in _names(repo)
    assert _build(repo, "--incremental") == "current"


@pytest.mark.parametrize(
    ("files", "more"),
    [
        ({}, ()),
        ({"price.ts": FIRST["price.ts"]}, ("--no-language", "typescript")),
        ({"price.ts": FIRST["price.ts"]}, ("--exclude", "*.ts")),
        ({"web/all.min.js": "function a(b){return b}" * 200}, ()),
    ],
    ids=["none is there", "the language is switched off", "a pattern leaves it out", "a minified one, which no build reads"],
)
def test_nothing_is_built_again_where_none_is_read(repo: Repo, files: dict[str, str], more: tuple[str, ...]) -> None:
    for name, text in files.items():
        repo.write(name, text)
    _build(repo, *more)
    was = resolve_graph(repo.path / ".code-intel/graph.db")
    assert _build(repo, "--incremental", *more) == "current"
    assert up_to_date(repo.path / ".code-intel/graph.db") == was


@pytest.mark.parametrize("committed", [False, True], ids=["open", "committed"])
@pytest.mark.parametrize("how", ["a question", "--incremental"])
@pytest.mark.parametrize(
    "beside", [None, "web/index.html", "pyproject.toml"], ids=["alone", "with the page that loads it", "with a new version"]
)
def test_it_is_seen_beside_a_language_that_no_question_waits_for(repo: Repo, how: str, beside: str | None, committed: bool) -> None:
    """An update of Rust takes long, so a question leaves its edits to the next build; that is no reason to leave this file, too."""
    repo.write("Cargo.toml", '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n')
    repo.write("src/lib.rs", "pub fn rate() -> i64 {\n    1\n}\n")
    repo.write("web/index.html", "<p>A shop</p>\n")
    repo.write("pyproject.toml", '[project]\nname = "shop"\nversion = "1"\n')
    repo.commit("Rust, and a page")
    _build(repo)
    repo.write("web/app.js", FIRST["price.js"])
    if beside == "web/index.html":
        repo.write(beside, '<p>A shop</p>\n<script type="module" src="app.js"></script>\n')
    elif beside is not None:
        repo.write(beside, '[project]\nname = "shop"\nversion = "2"\n')
    if committed:
        repo.commit("a script")
    if how == "a question":
        up_to_date(repo.path / ".code-intel/graph.db")
    else:
        _build(repo, how)
    assert {"rate", "price"} <= _names(repo)
