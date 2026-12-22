"""An update gives the graph a fresh build gives, whichever file or declaration goes away or comes back."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, load
from pipeline.invariants import diff_layer1

# Declarations are separated by an empty line.
FILES = {
    "src/types.ts": """export class Box { constructor(public id: number) {} show() { return 1 } }

export class Kid extends Box {}

export class Late extends Kid { constructor() { super(1) } show() { return 2 } }

export interface Store { load(): Box; each(run: (b: Box) => void): void }

export type Visit = (b: Box) => void
""",
    "src/use.ts": """import { Kid, Late } from "./types"

import type { Store, Visit } from "./types"

export function construct() { return new Kid(2).id }

export function late() { return new Late().show() }

export function display(s: Store) { s.load().show(); s.each((b) => b.show()) }

export const visit: Visit = (b) => { b.show() }
""",
    "src/index.ts": """export * from "./types"

export { construct as make } from "./use"
""",
    "src/choose.ts": """import { Box, Late } from "./index"

export function choose(k: string, run: (l: Late) => number): Late

export function choose(k: number, run: (b: Box) => number): Box

export function choose(k: any, run: any): any { return run(k) }
""",
    "src/calls.ts": """import { choose } from "./choose"

import { make } from "./index"

import * as all from "./index"

export function text() { return choose("a", (x) => x.show()).show() }

export function either(k: any) { return choose(k, (x) => x.show()).show() }

export function through() { make(); return new all.Box(1).show() }
""",
    "src/useCount.ts": """export function useCount() { return 1 }
""",
    "src/View.tsx": """import { useCount } from "./useCount"

import { choose } from "./choose"

export function Label() { return <b>{useCount()}</b> }

export function View() { choose(1, (b) => b.show()); return <Label /> }
""",
    "src/old.js": """const { construct } = require("./use")

const useCount = require("./useCount")

function legacy() { return construct() + useCount.useCount() }

module.exports = { legacy }
""",
    "shop/cart.py": """class Cart:
    def __init__(self):
        self.items = []


def cart():
    return Cart()
""",
}


def _build(repo: Repo, db: Path, *mode: str) -> KnowledgeGraph:
    args = ["build", "--repo", str(repo.path), "--frontend", str(repo.path), "--db", str(db), *mode]
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    return load(db)


def _without_each(text: str) -> list[str | None]:
    """No file at all, and the file without each of its declarations: one comes back as the next one goes."""
    parts = text.rstrip("\n").split("\n\n\n" if "\n\n\n" in text else "\n\n")
    return [None, *("\n\n".join(parts[:i] + parts[i + 1 :]) + "\n" for i in range(len(parts)) if len(parts) > 1)]


@pytest.mark.parametrize("name", FILES)
def test_an_update_equals_a_fresh_build(tmp_path: Path, name: str) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("start")
    updated = tmp_path / "updated" / "graph.db"
    start = _build(repo, updated)
    for i, text in enumerate([*_without_each(FILES[name]), FILES[name]]):
        if text is None:
            repo.git("rm", "-q", name)
        else:
            repo.write(name, text)
        repo.commit(f"version {i}")
        fresh = start if text == FILES[name] else _build(repo, tmp_path / f"fresh{i}" / "graph.db")
        diff = diff_layer1(_build(repo, updated, "--incremental"), fresh)
        assert diff.empty, f"{name} as\n{text}\n{diff}"


def test_an_import_whose_file_goes_and_comes_back(tmp_path: Path) -> None:
    """The file that imports it does not change. What it keeps in use goes and comes back all the same."""
    price = "export function bill() { return 1 }\n"
    files = {
        "src/entry.ts": 'import { bill } from "./price"\n\nexport function pay() { return bill() }\n',
        "src/price.ts": price,
        **{f"src/pad{n}.ts": f"export function pad{n}() {{ return {n} }}\n" for n in range(6)},
    }
    repo, web = Repo(tmp_path / "repo"), Repo(tmp_path / "web")
    repo.write("a.py", "x = 1\n")
    repo.commit("base")
    for path, text in files.items():
        web.write(path, text)
    web.commit("base")

    def rows(name: str, *mode: str) -> list[str]:
        db = tmp_path / name / "graph.db"
        sides = ["--repo", str(repo.path), "--frontend", str(web.path)]
        result = CliRunner().invoke(cli, ["build", *sides, "--db", str(db), *mode])
        assert result.exit_code == 0 and "falling back" not in result.output, result.output
        graph = load(db)
        return sorted(map(repr, [*graph.iter_nodes(), *graph.iter_edges()]))

    rows("kept")
    steps = [
        lambda: web.git("rm", "-q", "src/price.ts"),
        lambda: web.write("src/pad0.ts", "export const pad0 = 0\n"),
        lambda: web.write("src/price.ts", price),
    ]
    for number, step in enumerate(steps):
        step()
        web.git("add", "-A")
        updated, fresh = rows("kept", "--incremental"), rows(f"fresh{number}")
        assert updated == fresh, sorted(set(updated) ^ set(fresh))
