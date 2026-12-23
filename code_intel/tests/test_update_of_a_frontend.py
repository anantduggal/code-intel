"""An update of a ``--frontend`` tree gives what a build of the same tree gives, also for the files that did not change."""

from __future__ import annotations

from collections.abc import Callable
from itertools import chain
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import graph_dir
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo

READER = 'import { bill } from "./price"\n\nexport function pay(): number {\n  return bill()\n}\n'
PRICE = "export function bill(): number {\n  return 1\n}\n"
FILES = {
    "package.json": '{"name": "shop"}\n',
    "src/entry.ts": READER,
    "src/price.ts": PRICE,
    **{f"src/pad{n}.ts": f"export function pad{n}(): number {{\n  return {n}\n}}\n" for n in range(12)},
}
Step = Callable[[Repo], object]


def _writes(path: str, text: str) -> Step:
    def step(repo: Repo) -> None:
        repo.write(path, text)
        repo.git("add", path)

    return step


def _removes(path: str) -> Step:
    return lambda repo: repo.git("rm", "-q", "-f", path)


HISTORIES: dict[str, tuple[dict[str, str | None], list[Step]]] = {
    "the file it imports is new": ({"src/price.ts": None}, [_writes("src/price.ts", PRICE)]),
    "it goes and comes back": (
        {},
        [_removes("src/price.ts"), _writes("src/pad0.ts", "export const pad0 = 0\n"), _writes("src/price.ts", PRICE)],
    ),
    "the name it imports is new": ({"src/price.ts": "export const other = 1\n"}, [_writes("src/price.ts", PRICE)]),
    "a module it imports takes the name from a new one": (
        {"src/price.ts": 'export { bill } from "./rates"\n'},
        [_writes("src/rates.ts", PRICE)],
    ),
    "a name goes through two files that pass everything on": (
        {
            "src/price.ts": 'export * from "./all"\n',
            "src/all.ts": 'export * from "./rates"\n',
            "src/rates.ts": "export const other = 1\n",
        },
        [_writes("src/rates.ts", PRICE)],
    ),
    "a folder's index comes before the file": (
        {"src/entry.ts": READER.replace("./price", "./price/index"), "src/price.ts": None},
        [_writes("src/price/index.ts", PRICE)],
    ),
    "a class it extends is new": (
        {"src/entry.ts": 'import { Base } from "./base"\n\nexport class Sale extends Base {}\n'},
        [_writes("src/base.ts", "export class Base {\n  total(): number {\n    return 1\n  }\n}\n")],
    ),
    "the first file of a folder": ({}, [_writes("src/rates/cash.ts", "export const cash = 1\n")]),
    "the only file of a folder goes": (
        {"src/nested/deep/only.ts": "export const only = 1\n"},
        [_removes("src/nested/deep/only.ts"), _writes("src/nested/deep/only.ts", "export const only = 2\n")],
    ),
    "a file that nobody imports is new": ({}, [_writes("src/alone.ts", "export function alone(): number {\n  return 3\n}\n")]),
}


@pytest.mark.parametrize("name", HISTORIES)
def test_an_update_equals_a_build(tmp_path: Path, name: str) -> None:
    before, steps = HISTORIES[name]
    repo, web = Repo(tmp_path / "repo"), Repo(tmp_path / "web")
    repo.write("a.py", "def f():\n    return 1\n")
    repo.commit("base")
    for path, text in {**FILES, **before}.items():
        if text is not None:
            web.write(path, text)
    web.commit("base")

    def rows(db: str, *options: str) -> list[str]:
        out = tmp_path / db / "graph.db"
        done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--frontend", str(web.path), "--db", str(out), *options])
        assert done.exit_code == 0, done.output
        assert "falling back" not in done.output, done.output
        graph = load_graph(graph_dir(out))
        return sorted(map(repr, chain(graph.iter_nodes(), graph.iter_edges())))

    known = rows("kept")
    for number, step in enumerate(steps):
        step(web)
        updated, fresh = rows("kept", "--incremental"), rows(f"fresh{number}")
        assert fresh != known, "the step changes nothing, so this proves nothing"
        assert updated == fresh, sorted(set(updated) ^ set(fresh))
        known = fresh


SECOND = {
    "src/a/Row.tsx": "export function Row() {\n  return <b>x</b>\n}\n",
    "src/a/useCount.ts": "export function useCount() {\n  return 1\n}\n",
}


@pytest.mark.parametrize("path", SECOND)
@pytest.mark.parametrize("comes", [True, False], ids=["comes", "goes"])
@pytest.mark.parametrize("own", [True, False], ids=["the repository's own", "--frontend"])
def test_a_second_component_or_hook_of_a_name_changes_no_link_of_the_first(tmp_path: Path, path: str, comes: bool, own: bool) -> None:
    """The page does not import the second one, so nothing of the page's links may depend on it."""
    repo, web = Repo(tmp_path / "repo"), Repo(tmp_path / "web")
    repo.write("a.py", "def f():\n    return 1\n")
    repo.commit("base")
    page = 'import { Row } from "./b/Row"\nimport { useCount } from "./b/useCount"\n\nexport function Page() {\n  return <Row n={useCount()} />\n}\n'
    first = {name.replace("/a/", "/b/"): text for name, text in SECOND.items()}
    for name, text in {**FILES, **first, "src/Page.tsx": page, **({} if comes else {path: SECOND[path]})}.items():
        web.write(name, text)
    web.commit("base")
    sides = ["--repo", str(web.path)] if own else ["--repo", str(repo.path), "--frontend", str(web.path)]

    def rows(db: str, *options: str) -> list[str]:
        out = tmp_path / db / "graph.db"
        done = CliRunner().invoke(cli, ["build", *sides, "--db", str(out), *options])
        assert done.exit_code == 0, done.output
        graph = load_graph(graph_dir(out))
        return sorted(map(repr, chain(graph.iter_nodes(), graph.iter_edges())))

    before = rows("kept")
    (_writes(path, SECOND[path]) if comes else _removes(path))(web)
    updated, fresh = rows("kept", "--incremental"), rows("fresh")
    assert updated == fresh, sorted(set(updated) ^ set(fresh))
    links = [{row for row in side if "Page:Component" in row and ("RENDERS" in row or "USES_HOOK" in row)} for side in (before, fresh)]
    assert links[0] == links[1] and len(links[0]) == 2
