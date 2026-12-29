"""An update gives the graph a fresh build gives, whichever file or declaration goes away or comes back."""

import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import EdgeType
from code_intel.freshness import refresh
from code_intel.freshness.ask import up_to_date
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, load, stored_db_diff
from pipeline.invariants import diff_layer1
from pipeline.languages.ts_calls import Module, TsCallTracer
from pipeline.ts_parser import MEMBER_BODY
from pipeline.workspace_graph import _Move

# Declarations are separated by an empty line.
FILES = {
    "src/types.ts": """export class Box { constructor(public id: number) {} show() { return 1 } }

export class Kid extends Box {}

export class Late extends Kid { constructor() { super(1) } show() { return 2 } }

export interface Store { load(): Box; each(run: (b: Box) => void): void }

export type Visit = (b: Box) => void

export abstract class Sum { abstract pay(): number; all() { return this.pay() } }
""",
    "src/use.ts": """import { Kid, Late } from "./types"

import type { Store, Sum, Visit } from "./types"

export function construct() { return new Kid(2).id }

export function late() { return new Late().show() }

export function display(s: Store) { s.load().show(); s.each((b) => b.show()) }

export const visit: Visit = (b) => { b.show() }

export function total(s: Sum) { return s.pay() + s.all() }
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
    "src/kit.ts": """import { make } from "./index"

export const { id: first, ...others } = make as any

export const made = require("./use")
""",
    "src/reads.ts": """import { first, made } from "./kit"

export function read() { return [first, made.late()] }

export function unread() { return 0 }
""",
    "shop/cart.py": """class Cart:
    def __init__(self):
        self.items = []


def cart():
    return Cart()
""",
}


LAYOUTS = ("its own", "--frontend")  # a repository's TypeScript at its real paths, or a second tree under frontend/


def _build(repo: Repo, layout: str, db: Path, *mode: str) -> KnowledgeGraph:
    side = ["--frontend", str(repo.path)] if layout == "--frontend" else []
    result = CliRunner().invoke(
        cli, ["build", "--repo", str(repo.path), *side, "--db", str(db), "--verbose", *mode], catch_exceptions=False
    )
    assert result.exit_code == 0 and "falling back" not in result.output, result.output
    assert not mode or "Incremental:" in result.output, "a graph of an earlier build was taken, so this proves nothing"
    return load(db)


def _without_each(text: str) -> list[str | None]:
    """No file at all, and the file without each of its declarations: one comes back as the next one goes."""
    parts = text.rstrip("\n").split("\n\n\n" if "\n\n\n" in text else "\n\n")
    return [None, *("\n\n".join(parts[:i] + parts[i + 1 :]) + "\n" for i in range(len(parts)) if len(parts) > 1)]


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize(
    "names", [[name for name in FILES if not name.endswith(".py")], ["shop/cart.py"]], ids=["TypeScript", "Python alone"]
)
def test_an_update_equals_a_fresh_build(tmp_path: Path, names: list[str], layout: str) -> None:
    """The project once for each of these files, in a folder of its own, and each folder's own file goes through its versions."""
    repo = Repo(tmp_path / "repo")
    versions: dict[str, list[str | None]] = {}
    for number, name in enumerate(names):
        for path, text in FILES.items():
            repo.write(f"p{number}/{path}", text)
        versions[f"p{number}/{name}"] = [*_without_each(FILES[name]), FILES[name]]
    repo.commit("start")
    _build(repo, layout, tmp_path / "updated" / "graph.db")
    for step in range(max(map(len, versions.values()))):
        for path, texts in versions.items():
            if step < len(texts):
                (repo.path / path).unlink(missing_ok=True) if (text := texts[step]) is None else repo.write(path, text)
        repo.commit(f"version {step}")
        fresh = _build(repo, layout, tmp_path / f"fresh{step}" / "graph.db")
        diff = diff_layer1(_build(repo, layout, tmp_path / "updated" / "graph.db", "--incremental"), fresh)
        assert diff.empty, f"{[(path, texts[step]) for path, texts in versions.items() if step < len(texts)]}\n{diff}"


def test_a_file_that_hundreds_import(tmp_path: Path) -> None:
    """Where they can see the edit, all of them are read again. That costs no more than a full build however many they are, and less
    where others stay."""
    repo = Repo(tmp_path / "repo")
    repo.write("src/date.ts", "export function day() { return 1 }\n")
    repo.write("src/alone.ts", "export function alone() { return 1 }\n")
    for n in range(505):
        repo.write(f"src/use{n}.ts", f'import {{ day }} from "./date"\n\nexport function use{n}() {{ return day() }}\n')
    repo.commit("base")
    updated, fresh = (tmp_path / name / "graph.db" for name in ("updated", "fresh"))
    _build(repo, "its own", updated)
    repo.write("src/date.ts", "export function day(): number { return week() }\n\nexport function week() { return 7 }\n")
    again = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(updated), "--incremental", "--verbose"])
    assert again.exit_code == 0 and "505 need parsing" in again.output and "falling back" not in again.output
    _build(repo, "its own", fresh)
    assert not stored_db_diff(updated, fresh)


def test_an_edited_type_in_a_loop_pattern_is_built_again(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    repo.write(
        "src/types.ts", "export class Chunk { finish() {} }\nexport class Other { finish() {} }\nexport type Entry = [string, Chunk]\n"
    )
    repo.write(
        "src/use.ts",
        'import type { Entry } from "./types"\nexport function run(all: Entry[]) { for (const [, chunk] of all) chunk.finish() }\n',
    )
    repo.write("src/keep.ts", "export function keep() {}\n")
    repo.write("src/another.ts", "export function another() {}\n")
    repo.commit("start")
    kept, fresh = (tmp_path / name / "graph.db" for name in ("kept", "fresh"))
    _build(repo, "its own", kept)
    types = repo.path / "src/types.ts"
    repo.write("src/types.ts", types.read_text().replace("[string, Chunk]", "[string, Other]"))
    repo.commit("change the entry type")
    updated = _build(repo, "its own", kept, "--incremental")
    _build(repo, "its own", fresh)
    assert not stored_db_diff(kept, fresh)
    assert {edge.target_id for edge in updated.get_edges(EdgeType.CALLS, source_id="src/use.ts:run:Function")} == {
        "src/types.ts:Other.finish:Method"
    }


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


VALUES = {
    "src/make.ts": "export function make() { return { a: 1, b: 2 } }\n",
    "src/parts.ts": 'import { make } from "./make"\n\nexport const { a, b } = make()\n',
    "src/more.ts": 'import { a } from "./parts"\n\nexport const [first] = [a]\n',
}


def _kept_and_fresh(
    tmp_path: Path, layout: str, files: dict[str, str], steps: list[Callable[[Repo], object]]
) -> Iterator[tuple[str, list[str], list[str]]]:
    """After each step: what the update logged, and the rows of the updated graph and of a fresh one."""
    web = Repo(tmp_path / "web")
    for path, text in {**files, **{f"src/pad{n}.ts": f"export function pad{n}() {{ return {n} }}\n" for n in range(12)}}.items():
        web.write(path, text)
    web.commit("base")

    def rows(name: str, *mode: str) -> tuple[str, list[str]]:
        db = tmp_path / name / "graph.db"
        side = ["--frontend", str(web.path)] if layout == "--frontend" else []
        result = CliRunner().invoke(cli, ["build", "--repo", str(web.path), *side, "--db", str(db), "--verbose", *mode])
        assert result.exit_code == 0 and "falling back" not in result.output, result.output
        assert not mode or "Incremental:" in result.output, "a graph of an earlier build was taken, so this proves nothing"
        graph = load(db)
        return result.output, sorted(map(repr, [*graph.iter_nodes(), *graph.iter_edges()]))

    known = rows("kept")[1]
    for number, step in enumerate(steps):
        step(web)
        web.git("add", "-A")
        (log, updated), (_, fresh) = rows("kept", "--incremental"), rows(f"fresh{number}")
        assert fresh != known, "the step changes nothing, so this proves nothing"
        assert "Rows changed: " in log, "the whole graph was written anew, so the rows prove nothing"
        assert stored_db_diff(tmp_path / "kept" / "graph.db", tmp_path / f"fresh{number}" / "graph.db") == ""
        known = fresh
        yield log, updated, fresh


def _own(folder: str, text: str) -> str:
    """The text with names that no other folder has: what is used in one folder counts as used in all, so a name in common
    would hide that a symbol of this history stops or starts being used. A path keeps its words, as each stands behind a ``/``."""
    return re.sub(r"(?<!/)\b(again|bill|first|make|other|pay|read|tax)\b", rf"\1_{folder}", text)


class _Folder:
    """A folder of the repository, for a history that was written for a whole one."""

    def __init__(self, web: Repo, name: str) -> None:
        self.web, self.name = web, name

    def write(self, path: str, text: str) -> None:
        self.web.write(f"{self.name}/{path}", _own(self.name, text))

    def git(self, *words: str) -> None:
        self.web.git(*(f"{self.name}/{word}" if "/" in word else word for word in words))


HISTORIES: dict[str, tuple[dict[str, str], list[Callable[[Repo | _Folder], object]]]] = {
    "the reader of a value that is no symbol": (
        {**VALUES, "src/reads.ts": 'import { a } from "./parts"\n\nexport function read() { return a }\n'},
        [lambda web: web.write("src/reads.ts", 'import { a } from "./parts"\n\nexport function again() { return a }\n')],
    ),
    "the reader of one made with another": (
        {**VALUES, "src/reads.ts": 'import { first } from "./more"\n\nexport function read() { return first }\n'},
        [lambda web: web.write("src/reads.ts", 'import { first } from "./more"\n\nexport function again() { return first }\n')],
    ),
    "a new file comes before the one an import led to": (
        {
            "src/price/index.ts": "export function bill() { return 1 }\n",
            "src/pass.ts": 'export * from "./price"\n',
            "src/entry.ts": 'import { bill } from "./pass"\n\nexport function pay() { return bill() }\n',
        },
        [
            lambda web: web.write("src/price.ts", "export function bill() { return 2 }\n"),
            lambda web: (web.git("rm", "-q", "-f", "src/price.ts"), web.write("src/pad0.ts", "export const pad0 = 0\n")),
        ],
    ),
    "a module loaded behind a comment": (
        {
            "src/late.ts": "export const other = 1\n",
            "src/entry.ts": 'export async function pay() {\n  const late = await import(/* webpackChunkName: "late" */ "./late")\n  return late.bill()\n}\n',
        },
        [lambda web: web.write("src/late.ts", "export function bill() { return 1 }\n")],
    ),
    "a minified file becomes readable": (
        {
            "src/lib.js": "export function bill(){return 1}" + "".join(f"var a{n}=function(b){{return b+{n}}};" for n in range(40)) + "\n",
            "src/entry.ts": 'import { bill } from "./lib.js"\n\nexport function pay() { return bill() }\n',
        },
        [lambda web: web.write("src/lib.js", "export function bill() {\n  return 1\n}\n")],
    ),
    "several symbols on one line of a file that did not change": (
        {
            "src/make.ts": "export function make() { return 1 }\n\nexport function on(run: () => number) { return run }\n",
            "src/zed.ts": 'import { make } from "./make"\n\nexport class Zed { x = make(); m() { return 1 } }\n',
            "src/both.ts": 'import { make, on } from "./make"\n\nexport const zeta = on(() => make()), alpha = on(() => 2)\n',
        },
        [
            lambda web: web.write(
                "src/make.ts", "export function make() { return 2 }\n\nexport function on(run: () => number) { return run }\n"
            )
        ],
    ),
    "a module imported by a path of tsconfig.json": (
        {
            "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}\n',
            "src/shop/price.ts": "export function bill() { return 1 }\n",
            "src/entry.ts": 'import { bill } from "@/shop/price"\nimport { tax } from "@/shop/tax"\n\nexport function pay() { return bill() + tax() }\n',
        },
        [
            lambda web: web.write("src/shop/price.ts", "export function bill() { return 2 }\n\nexport const more = 1\n"),
            lambda web: web.write("src/shop/tax.ts", "export function tax() { return 1 }\n"),
            lambda web: web.git("mv", "src/shop/price.ts", "src/shop/cost.ts"),
        ],
    ),
    "a module imported by a name that Nuxt gives": (
        {
            "package.json": '{"dependencies": {"nuxt": "^4.0.0"}}\n',
            "nuxt.config.ts": "export default defineNuxtConfig({ alias: { shop: './src/shop' } })\n",
            "pages/list.vue": "<script setup>\nimport { bill } from '~/src/shop/price'\nimport { tax } from 'shop/tax'\nbill()\ntax()\n</script>\n",
            "src/shop/price.ts": "import { tax } from './tax'\nexport function bill() { return tax() }\n",
            "src/shop/tax.ts": "export function tax() { return 1 }\n",
        },
        [
            lambda web: web.write("app/src/shop/price.ts", "export function bill() { return 3 }\n"),
            lambda web: (web.git("rm", "-q", "-f", "app/src/shop/price.ts"), web.write("src/pad0.ts", "export const pad0 = 0\n")),
        ],
    ),
    "a package of the workspace": (
        {
            "package.json": '{"name": "root", "private": true, "workspaces": ["packages/*"]}\n',
            "packages/core/package.json": '{"name": "@shop/core", "version": "1.0.0", "main": "./dist/index.js"}\n',
            "packages/core/src/index.ts": 'export { bill } from "./price"\n',
            "packages/core/src/price.ts": "export function bill() { return 1 }\n",
            "packages/core/lib/notes.ts": "export const notes = 1\n",
            "packages/web/package.json": '{"name": "web", "dependencies": {"@shop/core": "1.0.0"}}\n',
            "packages/web/src/entry.ts": 'import { bill } from "@shop/core"\n\nexport function pay() { return bill() }\n',
        },
        [
            lambda web: web.write("packages/core/src/price.ts", "export const other = 1\n"),
            lambda web: web.write("packages/core/src/price.ts", "export function bill() { return 3 }\n"),
            lambda web: web.write("packages/core/lib/index.ts", "export const old = 1\n"),
        ],
    ),
    "several files at once": (
        {
            "src/price.ts": "export function bill() { return 1 }\n",
            "src/tax.ts": "export function tax() { return 1 }\n",
            "src/entry.ts": 'import { bill } from "./price"\n\nexport function pay() { return bill() }\n',
            "src/shop.ts": 'import { pay } from "./entry"\n\nexport function shop() { return pay() }\n',
        },
        [
            lambda web: (
                web.write("src/price.ts", "export function cost() { return 1 }\n"),
                web.write(
                    "src/entry.ts",
                    'import { cost } from "./price"\nimport { tax } from "./tax"\n\nexport function pay() { return cost() + tax() }\n',
                ),
                web.write("src/tax.ts", "export function tax() { return 2 }\n"),
            )
        ],
    ),
    "a second component and a second hook of one name come and go": (
        {
            "src/b/Row.tsx": "export function Row() { return <b>x</b> }\n",
            "src/b/useCount.ts": "export function useCount() { return 1 }\n",
            "src/Page.tsx": 'import { Row } from "./b/Row"\nimport { useCount } from "./b/useCount"\n\n'
            "export function Page() {\n  const n = useCount()\n  return n && <Row />\n}\n",
        },
        [
            lambda web: web.write("src/a/Row.tsx", "export function Row() { return <i>y</i> }\n"),
            lambda web: web.write("src/a/useCount.ts", "export function useCount() { return 2 }\n"),
            lambda web: (web.git("rm", "-q", "-f", "src/a/Row.tsx"), web.write("src/pad0.ts", "export const pad0 = 0\n")),
            lambda web: (web.git("rm", "-q", "-f", "src/a/useCount.ts"), web.write("src/pad0.ts", "export const pad0 = 1\n")),
        ],
    ),
    "one part of a joined type changes in another file": (
        {
            "src/a.ts": "export interface A {\n  one(): number\n}\n",
            "src/b.ts": "export interface B {\n  other(): number\n}\n",
            "src/both.ts": 'import type { A } from "./a"\nimport type { B } from "./b"\n\nexport type Both = A & B\n',
            "src/entry.ts": 'import type { Both } from "./both"\n\nexport function pay(it: Both) {\n  return it.two()\n}\n',
        },
        [
            lambda web: web.write("src/b.ts", "export interface B {\n  two(): number\n}\n"),
            lambda web: web.write("src/a.ts", "export interface A {\n  one(): number\n  two(): number\n}\n"),
            lambda web: web.write("src/b.ts", "export interface B {\n  other(): string\n}\n"),
        ],
    ),
    "a getter and a setter of one name in a file that is not edited": (
        {
            "src/box.ts": """export class Box {
  private kept = 1
  get size() { return this.kept }
  set size(n: number) { this.kept = check(n) }
  get wide() { return 1 } set wide(n: number) { check(n) }
}

export function check(n: number) { return n }
""",
            "src/use.ts": 'import { Box } from "./box"\n\nexport function grow(b: Box) { b.size = 2 }\n',
        },
        [
            lambda web: web.write("src/use.ts", 'import { Box } from "./box"\n\nexport function read(b: Box) { return b.size + b.wide }\n'),
            lambda web: web.write(
                "src/use.ts", 'import { Box } from "./box"\n\nexport function both(b: Box) { b.wide = b.size; b.size = 3 }\n'
            ),
        ],
    ),
    "a module loaded by an exported require": (
        {
            "src/price.ts": "export function bill() { return 1 }\n",
            "src/load.ts": 'export const price = require("./price")\n',
            "src/entry.ts": 'import { price } from "./load"\n\nexport function pay() { return price.bill() }\n',
        },
        [
            lambda web: web.write("src/price.ts", "export const other = 1\n"),
            lambda web: web.write("src/price.ts", "export function bill() { return 2 }\n"),
        ],
    ),
}


@pytest.mark.parametrize("layout", LAYOUTS)
def test_files_that_an_update_leaves_as_they_are(tmp_path: Path, layout: str) -> None:
    """The histories side by side, each in a folder of its own, after an edit elsewhere: so it is known what each is like before."""
    folders = {f"h{number}": history for number, history in enumerate(HISTORIES.values())}
    files = {f"{folder}/{path}": _own(folder, text) for folder, (texts, _) in folders.items() for path, text in texts.items()}
    before: dict[str, list[str]] = {}

    def together(step: int) -> Callable[[Repo], object]:
        return lambda web: [edits[step](_Folder(web, folder)) for folder, (_, edits) in folders.items() if step < len(edits)]

    def elsewhere(web: Repo) -> None:
        web.write("src/pad0.ts", "export const pad0 = 0\n")

    steps = [elsewhere, *(together(step) for step in range(max(len(edits) for _, edits in folders.values())))]
    for step, (_log, updated, fresh) in enumerate(_kept_and_fresh(tmp_path, layout, files, steps), -1):
        assert updated == fresh, sorted(set(updated) ^ set(fresh))
        for name, (folder, (_, edits)) in zip(HISTORIES, folders.items(), strict=True):
            rows = [row for row in fresh if re.match(rf"\w+\((source_)?id='(frontend/)?{folder}/", row)]  # its own files' alone
            assert rows and (not 0 <= step < len(edits) or rows != before[folder]), (
                f"step {step} of {name!r} changes nothing, so this proves nothing"
            )
            before[folder] = rows


def _says(path: str, **settings: object) -> Callable[[Repo], object]:
    """A step that puts settings into a JSON file, in place of those of the same name."""

    def step(web: Repo) -> None:
        file = web.path / path
        web.write(path, json.dumps({**(json.loads(file.read_text()) if file.exists() else {}), **settings}) + "\n")

    return step


SHOP = {
    "package.json": '{"name": "root", "private": true, "workspaces": ["packages/*"]}\n',
    "packages/core/package.json": '{"name": "@shop/core", "version": "1.0.0", "main": "./dist/index.js"}\n',
    "packages/core/src/index.ts": 'export { bill } from "./price"\n\nexport function price() { return 2 }\n',
    "packages/core/src/price.ts": "export function bill() { return 1 }\n",
    "packages/web/package.json": '{"name": "web", "dependencies": {"@shop/core": "1.0.0"}}\n',
    "packages/web/src/entry.ts": 'import { bill } from "@shop/core"\n\nexport function pay() { return bill() }\n',
    "packages/web/src/shop.ts": 'import { pay } from "./entry"\n\nexport function shop() { return pay() }\n',
}

#: An ordinary import reads the settings before any other question about them.
READS_THE_SETTINGS_FIRST = {"src/a.ts": 'import { z } from "zod"\nimport { b } from "@/b"\n\nexport const shape = [z, b]\n'}

#: What the settings of a project say: each in a repository of its own, for a ``package.json`` at the top speaks for all below it.
SETTINGS: dict[str, tuple[dict[str, str], list[Callable[[Repo], object]]]] = {
    "what a package.json says of a package of the workspace": (
        SHOP,
        [
            _says("packages/core/package.json", main="./src/price.ts"),
            _says("packages/core/package.json", main="./src/price.ts", name="@shop/kernel"),
            _says("packages/core/package.json", main="./dist/index.js", name="@shop/core", version="2.0.0"),
            _says("packages/web/package.json", dependencies={"@shop/core": "^2.0.0"}),
            _says("package.json", workspaces=["other/*"]),
            _says("package.json", workspaces=["packages/*"], version="1.0.0"),  # a text of its own, or a kept graph serves
        ],
    ),
    "a guess turns into a sure way": (
        {**SHOP, "packages/core/tsconfig.json": "{}\n"},
        [
            _says("packages/core/tsconfig.json", include=["src"]),
            _says("packages/core/tsconfig.json", include=["src"], compilerOptions={"outDir": "lib"}),
        ],
    ),
    "the paths of a tsconfig.json": (
        {
            "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/old/*"]}}}\n',
            "src/old/price.ts": "export function bill() { return 1 }\n",
            "src/new/price.ts": "export function bill() { return 2 }\n",
            "src/entry.ts": 'import { bill } from "@/price"\n\nexport function pay() { return bill() }\n',
            "src/shop.ts": 'import { pay } from "./entry"\n\nexport function shop() { return pay() }\n',
        },
        [
            _says("tsconfig.json", compilerOptions={"paths": {"@/*": ["./src/new/*"]}}),
            lambda web: (web.git("rm", "-q", "-f", "tsconfig.json"), web.write("src/pad0.ts", "export const pad0 = 0\n")),
            _says("tsconfig.json", compilerOptions={"baseUrl": "src/old", "paths": {"@/*": ["*"]}}),
        ],
    ),
    "which app a request comes from": (
        {
            "package.json": '{"name": "root", "private": true, "workspaces": ["apps/*"]}\n',
            "apps/one/package.json": '{"name": "one"}\n',
            "apps/two/package.json": '{"name": "two"}\n',
            **{
                f"apps/{app}/{name}": text
                for app in ("one", "two")
                for name, text in {
                    "server.js": 'const express = require("express")\nconst app = express()\n\nfunction price(req, res) { res.end("1") }\n\n'
                    'app.get("/api/price", price)\n',
                    "page.ts": 'export function page() { return fetch("/api/price") }\n',
                }.items()
            },
        },
        [
            lambda web: (web.git("rm", "-q", "-f", "apps/two/package.json"), web.write("src/pad0.ts", "export const pad0 = 0\n")),
            _says("apps/two/package.json", name="two"),
        ],
    ),
    "a name that an alias covers means a package once a package.json has it": (
        {
            "package.json": '{"name": "site"}\n',
            "tsconfig.json": '{"compilerOptions": {"baseUrl": "."}}\n',
            "src/api.ts": 'import { send } from "wire"\n\nexport function price() { return send("/api/price") }\n',
        },
        [_says("package.json", dependencies={"wire": "1.0.0"}), _says("package.json", dependencies={})],
    ),
    "a package that is a Next app, and is none": (
        {
            "package.json": '{"name": "site"}\n',
            "pages/api/bill.ts": "export default function handler() { return 1 }\n",
        },
        [
            _says("package.json", dependencies={"next": "15.0.0"}),
            _says("package.json", dependencies={"react": "19.0.0"}),
        ],
    ),
    "files that a glob means by an alias": (
        {
            "package.json": '{"name": "shop"}\n',
            "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/old/*"]}}}\n',
            "src/old/pages/a.ts": "export function page() { return 1 }\n",
            "src/new/pages/a.ts": "export function page() { return 2 }\n",
            **READS_THE_SETTINGS_FIRST,
            "src/main.ts": 'const pages = import.meta.glob("@/pages/*.ts")\n\nexport function all() { return pages }\n\nall()\n',
        },
        [_says("tsconfig.json", compilerOptions={"paths": {"@/*": ["./src/new/*"]}})],
    ),
    "a file that a computed path means by an alias": (
        {
            "package.json": '{"name": "shop"}\n',
            "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/old/*"]}}}\n',
            "src/old/pages/a.ts": "export function page() { return 1 }\n",
            "src/new/pages/a.ts": "export function page() { return 2 }\n",
            **READS_THE_SETTINGS_FIRST,
            "src/main.ts": 'export function open(name: string) { return import(`@/pages/${name}.ts`) }\n\nopen("a")\n',
        },
        [_says("tsconfig.json", compilerOptions={"paths": {"@/*": ["./src/new/*"]}})],
    ),
    "a computed path into a package, that is a folder once no package.json names it": (
        {
            "package.json": '{"name": "shop", "dependencies": {"jobs": "1.0.0"}}\n',
            "tsconfig.json": '{"compilerOptions": {"baseUrl": "."}}\n',
            "jobs/a.ts": "export function run() { return 1 }\n",
            **READS_THE_SETTINGS_FIRST,
            "src/main.ts": 'export function open(name: string) { return import(`jobs/${name}.ts`) }\n\nopen("a")\n',
        },
        [_says("package.json", dependencies={}), _says("package.json", dependencies={"jobs": "2.0.0"})],
    ),
    "a built path that a package gets, whose sources move": (
        {
            "package.json": '{"name": "shop", "main": "src/main.ts", "dependencies": {"umzug": "3.0.0"}}\n',
            "tsconfig.json": '{"compilerOptions": {"outDir": "dist", "rootDir": "src"}}\n',
            "src/migrations/a.ts": "export async function up(db: any) { return db }\n",
            **READS_THE_SETTINGS_FIRST,
            "src/main.ts": 'import { Umzug } from "umzug"\n\nexport const runner = new Umzug({ migrations: { glob: "dist/migrations/*.js" } })\n',
        },
        [_says("tsconfig.json", compilerOptions={"outDir": "build", "rootDir": "src"})],
    ),
}


@pytest.mark.parametrize("layout", LAYOUTS)
@pytest.mark.parametrize("name", SETTINGS)
def test_an_update_follows_what_the_settings_say(tmp_path: Path, name: str, layout: str) -> None:
    for _log, updated, fresh in _kept_and_fresh(tmp_path, layout, *SETTINGS[name]):
        assert updated == fresh, sorted(set(updated) ^ set(fresh))


@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_project_file_that_moves_no_import_has_no_file_read_again(tmp_path: Path, layout: str) -> None:
    steps = [
        _says("package.json", version="1.0.1", devDependencies={"vitest": "3.0.0"}, scripts={"test": "vitest"}),
        _says("packages/core/package.json", version="1.0.0", exports=None),
        _says("packages/web/package.json", dependencies={"@shop/core": "^1.0.0", "react": "19.0.0"}),
        _says("tsconfig.json", compilerOptions={"strict": True}),
    ]
    files = {**SHOP, "tsconfig.json": "{}\n"}
    for log, updated, fresh in _kept_and_fresh(tmp_path, layout, files, steps):
        assert updated == fresh, sorted(set(updated) ^ set(fresh))
        assert "Incremental: 0 files changed" in log and "Removed 0 nodes" in log and "Cascade" not in log, log


@pytest.mark.parametrize("layout", LAYOUTS)
def test_an_update_reads_the_changed_file_and_those_that_import_it(tmp_path: Path, layout: str) -> None:
    files = {
        "src/price.ts": "export function bill() { return 1 }\n",
        "src/pass.ts": 'export * from "./price"\n',
        "src/entry.ts": 'import { bill } from "./pass"\n\nexport function pay() { return bill() }\n',
    }
    [(log, updated, fresh)] = _kept_and_fresh(
        tmp_path,
        layout,
        files,
        [lambda web: web.write("src/price.ts", "export function bill(): number { return 1 }\n\nexport const tax = 1\n")],
    )
    assert updated == fresh, sorted(set(updated) ^ set(fresh))
    # entry.ts says bill; pass.ts hands every name on, and shows nothing of its own. A second tree is read by what imports what.
    assert f"Cascade: {1 if layout == LAYOUTS[0] else 2} additional files" in log, log


@pytest.mark.parametrize("layout", LAYOUTS)
def test_a_question_after_an_edit_traces_without_moving_rows(tmp_path: Path, layout: str) -> None:
    repo = Repo(tmp_path / "web")
    prices = "function bill() { return 1 }\nfunction price() { return 2 }\nexports.bill = "
    repo.write("frontend/price.js", prices + "bill;\n")
    repo.write("frontend/pay.js", "const lib = require('./price');\nfunction pay() { return lib.bill() }\n")
    repo.write("tool", "#!/usr/bin/env node\nconsole.log(1)\n")
    for n in range(12):
        repo.write(f"src/pad{n}.ts", f"export const pad{n} = {n}\n")
    repo.commit("base")
    db, fresh = tmp_path / "kept/graph.db", tmp_path / "fresh/graph.db"
    _build(repo, layout, db)
    repo.write("frontend/price.js", prices + "price;\n")
    redo = refresh._redo_own_typescript
    copies = []

    def counted(*args, **kwargs):
        with (
            patch.object(_Move, "node", autospec=True, side_effect=_Move.node) as nodes,
            patch.object(_Move, "edge", autospec=True, side_effect=_Move.edge) as edges,
        ):
            redo(*args, **kwargs)
            copies.append((nodes.call_count, edges.call_count))

    with (
        patch.object(refresh, "_redo_own_typescript", counted),
        patch.object(refresh, "ts_alone", wraps=refresh.ts_alone) as views,
    ):
        updated = up_to_date(db)
    assert views.call_count == (1 if layout == "its own" else 0)
    assert copies == ([(0, 0)] if layout == "its own" else [])
    graph = load(updated)
    mount = "frontend/" if layout == "--frontend" else ""
    calls = graph.get_edges(EdgeType.CALLS, f"{mount}frontend/pay.js:pay:Function")
    assert f"{mount}frontend/price.js:price:Function" in {edge.target_id for edge in calls}
    assert [(n.metadata or {})[MEMBER_BODY] for n in graph.iter_nodes() if MEMBER_BODY in (n.metadata or {})] == [
        "frontend/frontend/price.js:price:Function"
    ]
    _build(repo, layout, fresh)
    assert not stored_db_diff(updated, fresh)


def test_python_and_typescript_of_one_repository(tmp_path: Path) -> None:
    """Both languages in one folder called frontend, and a client whose route comes, moves and goes."""
    route = 'from fastapi import FastAPI\n\napp = FastAPI()\n\n\n@app.get("/v1/{}")\ndef listed():\n    return []\n'
    client = 'import request from "./request"\n\nexport function list() {{\n  return request.get("/v1/{}")\n}}\n'
    files = {
        "frontend/tools.py": "def bill():\n    return 1\n",
        "frontend/price.ts": "export function bill() { return 1 }\n",
        "frontend/pay.ts": 'import { bill } from "./price"\n\nexport class Pay { run() { return bill() } }\n\nexport const pay = new Pay()\n',
        "shop/__init__.py": "",
        "shop/routes.py": route.format("orders"),
        "shop/use.py": "from shop.routes import listed\n\n\ndef use():\n    return listed()\n",
        "packages/app/src/api/orders.ts": client.format("orders"),
        "server/app.ts": 'import express from "express"\n\nconst app = express()\n\napp.get("/v1/bills", function bills(req, res) { res.end() })\n',
    }
    steps = [
        lambda repo: repo.write("frontend/price.ts", "export function bill() { return 2 }\n\nexport function late() { return 3 }\n"),
        lambda repo: repo.write("frontend/tools.py", "def bill():\n    return 2\n\n\ndef late():\n    return bill()\n"),
        lambda repo: repo.write("packages/app/src/api/orders.ts", client.format("bills")),
        lambda repo: repo.write("shop/routes.py", route.format("items")),
        lambda repo: repo.write("packages/app/src/api/orders.ts", client.format("items")),
        lambda repo: repo.write("shop/routes.py", route.format("things")),
        lambda repo: repo.write("frontend/late/new.ts", 'import { late } from "../price"\n\nexport function newer() { return late() }\n'),
        lambda repo: repo.git("rm", "-q", "-f", "frontend/price.ts"),
        lambda repo: repo.git("rm", "-q", "-r", "-f", "frontend/late"),
    ]
    for number, (_log, updated, fresh) in enumerate(_kept_and_fresh(tmp_path, "its own", files, steps)):
        assert updated == fresh, (number, sorted(set(updated) ^ set(fresh)))


def test_the_graph_holds_every_module_that_the_tracer_follows(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An update finds the files to read again by the imports of the graph, so one that only the tracer sees would be missed."""
    forms = {
        "named": 'import { f } from "./m{}"\nexport const x = f()\n',
        "default": 'import f from "./m{}"\nexport const x = f()\n',
        "namespace": 'import * as m from "./m{}"\nexport const x = m.f()\n',
        "type": 'import type { T } from "./m{}"\nexport function x(t: T) { return t.run() }\n',
        "inline type": 'import { type T } from "./m{}"\nexport function x(t: T) { return t.run() }\n',
        "re-export": 'export { f } from "./m{}"\n',
        "renamed": 'export { f as g } from "./m{}"\n',
        "star": 'export * from "./m{}"\n',
        "star as": 'export * as m from "./m{}"\n',
        "import()": 'export async function x() { const m = await import("./m{}"); return m.f() }\n',
        "import() behind a comment": 'export async function x() { const m = await import(/* c */ "./m{}"); return m.f() }\n',
        "import() of a template": "export async function x() { const m = await import(`./m{}`); return m.f() }\n",
        "require": 'const m = require("./m{}")\nexport const x = m.f()\n',
        "require behind a comment": 'const m = require(/* c */ "./m{}")\nexport const x = m.f()\n',
        "destructured require": 'const { f } = require("./m{}")\nexport const x = f()\n',
        "exported require": 'export const m = require("./m{}")\n',
        "typeof import": 'export function x(m: typeof import("./m{}")) { return m.f() }\n',
        "import type of": 'export function x(t: import("./m{}").T) { return t.run() }\n',
    }
    repo = Repo(tmp_path / "repo")
    for number, text in enumerate(forms.values()):
        repo.write(f"src/m{number}.ts", "export function f() { return 1 }\nexport default f\nexport class T { run() { return 1 } }\n")
        repo.write(f"src/use{number}.ts", text.replace("{}", str(number)))
        repo.write(
            f"src/reads{number}.ts", f'import * as all from "./use{number}"\nexport const y = all.x ?? all.f ?? all.g ?? all.m.f()\n'
        )
    repo.commit("base")
    followed: list[tuple[str, str]] = []
    target = TsCallTracer.target

    def noted(self: TsCallTracer, m: Module, spec: str, loaded_by: str | None = None) -> Module | None:
        found = target(self, m, spec, loaded_by)
        if found is not None and found is not m:
            followed.append((m.path.removeprefix("frontend/"), found.path.removeprefix("frontend/")))
        return found

    monkeypatch.setattr(TsCallTracer, "target", noted)
    graph = _build(repo, "its own", tmp_path / "out" / "graph.db")
    imports = {(e.source_id.split(":")[0], e.target_id.split(":")[0]) for e in graph.get_edges(EdgeType.IMPORTS)}
    assert len(set(followed)) > len(forms)
    assert set(followed) <= imports, sorted(set(followed) - imports)


@pytest.mark.parametrize(
    ("default", "readers"),
    [
        (
            "export default function View(props: any) { return %s }\n",
            {"src/load.ts": 'export async function load() { const all = await import("./view"); return all.other() }\n'},
        ),
        (
            "const View = (props: any) => { return %s }\nexport default View\n",
            {"src/load.ts": 'import * as all from "./view"\nexport const load = () => all.other()\n'},
        ),
        (
            "function View(props: any) { return %s }\nexport { View as default }\n",
            {
                "src/pass.ts": 'export { default } from "./view"\n',
                "src/load.ts": 'export const load = () => import("./pass")\n',
            },
        ),
    ],
    ids=["dynamic-function", "namespace-arrow", "re-export"],
)
def test_a_default_import_keeps_the_current_definition_alive(tmp_path: Path, default: str, readers: dict[str, str]) -> None:
    view = default + "\nexport function other() { return 1 }\n"
    files = {"src/view.tsx": view % "null", **readers}
    steps = [lambda web: web.write("src/view.tsx", view % "<b />"), lambda web: web.write("src/view.tsx", view % "undefined")]
    for _log, updated, fresh in _kept_and_fresh(tmp_path, "its own", files, steps):
        assert updated == fresh, sorted(set(updated) ^ set(fresh))


def test_the_first_override_of_a_method_comes_and_goes_in_another_file(tmp_path: Path) -> None:
    """The method itself is marked for it, in a file that nobody edited and that the update does not read."""
    files = {
        "src/job.ts": "export class Job { run() { return 1 } }\n",
        "src/use.ts": "import { Job } from './job'\n\nexport function use(job: Job) { return job.run() }\n",
        "src/late.ts": "export const late = 1\n",
    }
    late = "import { Job } from './job'\n\nexport class Late extends Job { run() { return 2 } }\n"
    steps = [lambda web: web.write("src/late.ts", late), lambda web: web.write("src/late.ts", "export const late = 2\n")]
    marks = []
    for _, updated, fresh in _kept_and_fresh(tmp_path, "its own", files, steps):
        assert updated == fresh
        marks.append(
            "dispatches" in next(row for row in fresh if row.startswith("Node(") and "src/job.ts:Job.run:Method" in row.split(",")[0])
        )
    assert marks == [True, False]


def test_a_type_that_is_named_with_its_module_changes(tmp_path: Path) -> None:
    """Nothing but ``import("./shop").Shop[]`` leads from one file to the other, also where a file between them names the type for a third."""
    files = {
        "src/shop.ts": "export class Shop { open() { return 1 } }\n",
        "src/use.ts": "export function use(shops: import('./shop').Shop[]) { return shops[0].open() }\n",
        "src/held.ts": "export interface Held { shops: import('./shop').Shop[] }\n",
        "src/far.ts": "import type { Held } from './held'\n\nexport function far(held: Held) { return held.shops[0].open() }\n",
    }
    steps = [
        lambda web: web.write("src/shop.ts", files["src/shop.ts"].replace("open()", "close()")),
        lambda web: web.write("src/shop.ts", "// again\n" + files["src/shop.ts"]),
        lambda web: web.write("src/use.ts", files["src/use.ts"].replace("[]", " | null").replace("[0]", "?")),
    ]
    called = []
    for _, updated, fresh in _kept_and_fresh(tmp_path, "its own", files, steps):
        assert updated == fresh
        opens = "target_id='src/shop.ts:Shop.open:Method'"
        called.append(
            [any(row.startswith(f"Edge(source_id='src/{user}.ts:{user}:Function', {opens}") for row in fresh) for user in ("use", "far")]
        )
    assert called == [[False, False], [True, True], [True, True]]


def test_what_a_mixin_is_given_changes(tmp_path: Path) -> None:
    """The function that makes the class, the calls of it and the base stand in four files. What one of them says is a link of another's."""
    mix = "export function mix(Base: any): any {\n  return class extends %s { open() { return 2 } }\n}\n"
    files = {
        "src/y.ts": "export class Y { open() { return 1 } }\n\nexport class W { open() { return 9 } }\n",
        "src/mix.ts": mix % "Base",
        "src/a.ts": "import { mix } from './mix'\nimport { Y } from './y'\n\nexport class A extends mix(Y) {}\n",
        "src/b.ts": "import { mix } from './mix'\nimport { W } from './y'\n\nexport const b = [mix, W]\n",
    }
    steps: list[tuple[Callable[[Repo], object], set[str]]] = [
        (lambda web: web.write("src/b.ts", files["src/b.ts"] + "\nexport class B extends mix(W) {}\n"), {"Y", "W"}),
        (lambda web: web.write("src/mix.ts", mix % "Object"), set()),
        (lambda web: web.write("src/mix.ts", (mix % "Base") + "\nexport const more = 1\n"), {"Y", "W"}),
        (lambda web: web.write("src/a.ts", files["src/a.ts"].replace("mix(Y)", "Y")), {"W"}),
        (lambda web: web.write("src/y.ts", files["src/y.ts"].replace("class W", "class V")), set()),
    ]
    results = _kept_and_fresh(tmp_path, "its own", files, [step for step, _ in steps])
    for (_, updated, fresh), (_, bases) in zip(results, steps, strict=True):
        assert updated == fresh
        if bases:
            mixin = load(tmp_path / "kept/graph.db").get_node("src/mix.ts:mix.class:Class")
            assert mixin and mixin.metadata and mixin.metadata["base_asked"] == ["frontend/src/mix.ts:mix:Function", 0]
        links = [row for row in fresh if "src/mix.ts:mix.class:Class" in row.split(" -> ")[0] and "EXTENDS" in row]
        assert {base for base in ("Y", "W") if any(f"src/y.ts:{base}:Class" in row for row in links)} == bases, links


@pytest.mark.parametrize("edited", ["src/a.ts", "src/b.ts"])
def test_the_paths_that_a_file_gives_on_are_noted_in_one_order(tmp_path: Path, edited: str) -> None:
    """An update walks the edited file and the one that calls it, a build all of them: what the calls hand on is the same list."""
    runs = """import { Umzug } from "umzug"

export function run(glob: string): number { new Umzug({ migrations: { glob } }); return 1 }
"""
    files = {
        "src/a.ts": runs.replace("run(", "first("),
        "src/b.ts": runs.replace("run(", "second("),
        "src/main.ts": 'import { first } from "./a"\nimport { second } from "./b"\n\nexport const all = first("a/*.ts") + second("b/*.ts")\n',
    }
    [(log, updated, fresh)] = _kept_and_fresh(
        tmp_path, "its own", files, [lambda web: web.write(edited, files[edited].replace("): number", "): any"))]
    )
    assert "Cascade: 1 additional files" in log, log
    assert updated == fresh, sorted(set(updated) ^ set(fresh))


def test_a_module_that_is_loaded_behind_a_comment(tmp_path: Path) -> None:
    """``import(/* webpackChunkName: "till" */ "./shop")`` in a file between the changed one and the one that calls it."""
    loads = {
        "chunk": 'export const load = () => import(/* webpackChunkName: "till" */ "./shop")\n',
        "lines": 'export const load = () =>\n  import(\n    // "./other"\n    /* a * b ** */ /* webpackPrefetch: true */\n    "./shop"\n  )\n',
        "apart": 'export const load = () => import /* later */ ("./shop")\n',
        "awaited": 'export const held = await import(/* later */ "./shop")\n',
        "require": 'export const held = require(/* "./other" */ "./shop")\n',
        **{  # what ends a line, by https://tc39.es/ecma262/#sec-line-terminators
            name: f'export const load = () => import( // later{end}"./shop")\n'
            for name, end in {"cr": "\r", "separator": "\u2028", "paragraph": "\u2029"}.items()
        },
    }
    shop = "export function open() { return 1 }\n\nfunction one() { return 1 }\n\nfunction two() { return 2 }\n\nexport default one\n"
    files = {"src/shop.ts": shop}
    for name, text in loads.items():
        files[f"src/{name}.ts"] = text
        held, how = ("held", "held") if "const held" in text else ("load", "(await load())")
        use = f'import {{ {held} }} from "./{name}"\n\nexport async function {name}Far() {{\n  const all = {how}\n  return [all.open(), all.default()]\n}}\n'
        files[f"src/{name}-far.ts"] = use
    steps: list[tuple[Callable[[Repo], object], set[str]]] = [
        (lambda web: web.write("src/shop.ts", shop.replace("open()", "close()")), {"one"}),
        (lambda web: web.write("src/shop.ts", "// again\n" + shop), {"open", "one"}),
        (lambda web: web.write("src/shop.ts", shop.replace("default one", "default two")), {"open", "two"}),  # both functions stay
    ]
    for (_, updated, fresh), (_, called) in zip(
        _kept_and_fresh(tmp_path, "its own", files, [step for step, _ in steps]), steps, strict=True
    ):
        assert updated == fresh, sorted(set(updated) ^ set(fresh))
        for name in loads:
            links = [row for row in fresh if f"{name}Far:" in row and "CALLS" in row]
            assert {to for to in ("open", "one", "two") if any(f"shop.ts:{to}:" in row for row in links)} == called, (name, links)
