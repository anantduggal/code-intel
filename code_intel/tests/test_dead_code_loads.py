"""A file that is loaded by a path which is not written out is used, though no other file says its name (pipeline/languages/ts_loads.py)."""

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.review.snapshot import build_graph
from code_intel.tests.differential import Repo, load
from pipeline.globs import Glob, literal

PLUGIN = """export default function run() {
  return help()
}
export function setup() {
  return 2
}
function help() {
  return 3
}
function spare() {
  return 4
}
"""
OTHER = "export default function lonely() {\n  return 1\n}\n"
NAME = "const name = process.argv[2]\n"
RUN = "m.default(m.setup())\n"
PATH = "import path from 'node:path'\n"

#: how src/use.ts loads src/plugins/one.ts, and nothing else of src/other.ts
LOADED = {
    "a_template": f"{NAME}const m = await import(`./plugins/${{name}}.ts`)\n{RUN}",
    "a_template_without_an_ending": f"{NAME}const m = await import(`./plugins/${{name}}`)\n{RUN}",
    "the_name_of_the_compiled_file": f"{NAME}const m = await import(`./plugins/${{name}}.js`)\n{RUN}",
    "added": f"{NAME}const m = await import('./plugins/' + name)\n{RUN}",
    "a_folder_in_a_constant": f"{NAME}const dir = './plugins'\nconst m = await import(`${{dir}}/${{name}}.ts`)\n{RUN}",
    "from_the_file's_folder": f"{NAME}{PATH}const m = await import(path.join(import.meta.dirname, 'plugins', name))\n{RUN}",
    "from_the_file's_folder_by_its_address": (
        f"{NAME}import {{ dirname, join }} from 'path'\nimport {{ fileURLToPath }} from 'url'\n"
        f"const here = dirname(fileURLToPath(import.meta.url))\nconst m = await import(join(here, 'plugins', `${{name}}.ts`))\n{RUN}"
    ),
    "an_address": f"{NAME}const m = await import(new URL(`./plugins/${{name}}.ts`, import.meta.url).href)\n{RUN}",
    "a_path_made_an_address": (
        f"{NAME}{PATH}import {{ pathToFileURL }} from 'node:url'\n"
        f"const m = await import(pathToFileURL(path.resolve(__dirname, 'plugins', name)).href)\n{RUN}"
    ),
    "then": f"{NAME}import(`./plugins/${{name}}.ts`).then((m) => m.default(m.setup()))\n",
    "then_taken_apart": f"{NAME}import('./plugins/' + name).then(({{ default: run, setup }}) => run(setup()))\n",
    "a_glob_for_the_type_checker": "console.log((import.meta as any).glob('./plugins/*.ts'))\n",
    "a_folder_as_an_address": (
        f"{NAME}const dir = new URL('./plugins/', import.meta.url)\nconst m = await import(new URL(name, dir).href)\n{RUN}"
    ),
    "one_of_two": f"const m = await import(process.argv[2] ? './plugins/one.js' : './plugins/two.js')\n{RUN}",
    "each_of_a_list": f"const all = ['./plugins/two.js', './plugins/one.js'] as const\nfor (const path of all) {{\n  const m = await import(path)\n  {RUN}}}\n",
    "a_list_that_is_read_elsewhere_too": (
        "const all = ['./plugins/one.js']\nconsole.log(all.length, all.includes('x'), all[0], all.map((path) => path))\n"
        f"export type Path = (typeof all)[number]\nfor (const path of all) {{\n  const m = await import(path)\n  {RUN}}}\n"
    ),
    "a_list_in_its_place": f"for (const path of ['./plugins/one']) {{\n  const m = await import(path)\n  {RUN}}}\n",
    "a_list_that_is_mapped": f"const all = ['./plugins/one.ts']\nfor (const m of await Promise.all(all.map((path) => import(path)))) {RUN}",
    "required": f"{NAME}const m = require(`./plugins/${{name}}`)\n{RUN}",
    "required_from_the_file's_folder": f"{NAME}const {{ join }} = require('path')\nconst m = require(join(__dirname, 'plugins', name))\n{RUN}",
    "an_alias_of_the_project": f"{NAME}const m = await import(`@/plugins/${{name}}.ts`)\n{RUN}",
    "a_glob": "const all = import.meta.glob('./plugins/*.ts', { eager: true })\nconsole.log(all)\n",
    "a_glob_from_the_root": "console.log(import.meta.glob('/src/plugins/*.ts'))\n",
    "a_glob_with_an_alias": "console.log(import.meta.glob('@/plugins/**/*.ts'))\n",
    "a_list_of_globs": "console.log(import.meta.glob(['./plugins/*.ts', '!**/two.ts']))\n",
    "a_context": "const c = require.context('./plugins', false, /\\.ts$/)\nconsole.log(c.keys().map(c))\n",
    "a_context_of_webpack": "console.log(import.meta.webpackContext('./plugins', { recursive: true, regExp: /one\\.ts$/ }))\n",
}


def _graph(tmp_path: Path, files: dict[str, str]) -> KnowledgeGraph:
    config = {
        "package.json": '{"name": "shop", "type": "module", "dependencies": {"koa": "2"}}\n',
        "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["./src/*"]}}}\n',
    }
    for path, text in (config | files).items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    return build_graph(tmp_path, sorted(config | files))


def _said(graph: KnowledgeGraph) -> dict[str, str]:
    """name -> the list in which it stands"""
    functions = [
        n for n in graph.iter_nodes() if n.kind == NodeKind.FUNCTION and (n.metadata or {}).get("dead_status") in ("dead", "suspected")
    ]
    return {n.name: (n.metadata or {}).get("dead_detail", "") for n in functions}


def _dead(tmp_path: Path, files: dict[str, str]) -> dict[str, str]:
    return _said(_graph(tmp_path, files))


SPARE = {"spare": "confirmed", "lonely": "confirmed"}


@pytest.mark.parametrize("name", LOADED)
def test_a_file_that_is_loaded_by_a_path_with_a_computed_part(tmp_path: Path, name: str) -> None:
    files = {"src/plugins/one.ts": PLUGIN, "src/other.ts": OTHER, "src/use.ts": LOADED[name]}
    assert _dead(tmp_path, files) == SPARE


AT_THE_ROOT = {
    "dirname": f"{NAME}{PATH}const m = await import(path.join(import.meta.dirname, 'plugins', name))\n{RUN}",
    "__dirname": f"{NAME}{PATH}const m = require(path.join(__dirname, 'plugins', name))\n{RUN}",
    "an_address": f"{NAME}const m = await import(new URL(`./plugins/${{name}}.ts`, import.meta.url).href)\n{RUN}",
    "a_template": f"{NAME}const m = await import(`./plugins/${{name}}.ts`)\n{RUN}",
    "a_context": "console.log(require.context('./plugins', true))\n",
    "a_glob": "console.log(import.meta.glob('/plugins/*.ts'))\n",
}


@pytest.mark.parametrize("name", AT_THE_ROOT)
def test_a_load_from_the_root_of_the_repository(tmp_path: Path, name: str) -> None:
    assert _dead(tmp_path, {"plugins/one.ts": PLUGIN, "other.ts": OTHER, "use.ts": AT_THE_ROOT[name]}) == SPARE


@pytest.mark.parametrize("path", ["@shop/plugins/src", "@shop/plugins/by-name"])
def test_a_load_from_a_package_of_the_repository(tmp_path: Path, path: str) -> None:
    """One that the app's package.json names as a dependency is no package from outside."""
    files = {
        "package.json": '{"name": "all", "private": true, "workspaces": ["packages/*"]}\n',
        "packages/plugins/package.json": '{"name": "@shop/plugins", "exports": {"./by-name/*": "./src/*.ts", "./src/*": "./src/*"}}\n',
        "packages/plugins/src/one.ts": PLUGIN,
        "packages/app/package.json": '{"name": "app", "dependencies": {"@shop/plugins": "workspace:*"}}\n',
        "packages/app/src/other.ts": OTHER,
        "packages/app/src/use.ts": f"{NAME}const m = await import(`{path}/${{name}}`)\n{RUN}",
    }
    assert _dead(tmp_path, files) == SPARE


def test_without_the_load_nothing_is_used(tmp_path: Path) -> None:
    files = {"src/plugins/one.ts": PLUGIN, "src/other.ts": OTHER, "src/use.ts": "console.log(1)\n"}
    assert _dead(tmp_path, files) == SPARE | {"run": "confirmed", "setup": "confirmed", "help": "orphaned_chain"}


LEFT_OUT = {
    "by_the_glob": "console.log(import.meta.glob(['./plugins/*.ts', '!**/two.ts']))\n",
    "by_the_ending": f"{NAME}console.log(await import(`./plugins/${{name}}.tsx`))\n",
    "by_the_start": f"{NAME}console.log(await import(`./plugins/o${{name}}.ts`))\n",
    "by_the_context": "console.log(require.context('./plugins', false, /one\\.ts$/))\n",
    "by_a_context_without_its_folders": "console.log(require.context('./', false, /two\\.ts$/))\n",
}


@pytest.mark.parametrize("name", LEFT_OUT)
def test_what_the_pattern_leaves_out_is_dead(tmp_path: Path, name: str) -> None:
    files = {"src/plugins/two.ts": OTHER, "src/use.ts": LEFT_OUT[name]}
    assert _dead(tmp_path, files) == {"lonely": "confirmed"}


ONE = {
    "default": {"setup": "confirmed"},
    "setup": {"run": "confirmed", "help": "orphaned_chain"},
}


@pytest.mark.parametrize("name", ONE)
def test_a_glob_that_takes_one_export(tmp_path: Path, name: str) -> None:
    use = f"console.log(import.meta.glob('./plugins/*.ts', {{ import: '{name}' }}))\n"
    assert _dead(tmp_path, {"src/plugins/one.ts": PLUGIN, "src/use.ts": use}) == {"spare": "confirmed"} | ONE[name]


def test_a_glob_for_the_text_of_files_runs_none(tmp_path: Path) -> None:
    use = "console.log(import.meta.glob('./*.ts', { query: '?raw' }))\n"
    assert _dead(tmp_path, {"src/other.ts": OTHER, "src/use.ts": use}) == {"lonely": "confirmed"}


PERHAPS = {  # the path says little or nothing: these files may be meant
    "nothing_is_known": "for (const file of process.argv) console.log(await import(file))\n",
    "beside_the_file": f"{NAME}console.log(await import(`./${{name}}`))\n",
    "above_the_file": f"{NAME}console.log(await import(`../${{name}}`))\n",
    "the_end_only": f"{NAME}console.log(await import(`${{name}}/other.ts`))\n",
    "from_where_it_is_started": f"{NAME}{PATH}console.log(await import(path.resolve('src', name)))\n",
    "an_unknown_alias": "import start from '~/other'\nconsole.log([start])\n",
    "an_unknown_alias_of_two_parts": "import start from '@app/other'\nconsole.log([start])\n",
    "an_unknown_alias_and_a_computed_name": f"{NAME}console.log(await import(`~/oth${{name}}`))\n",
}


@pytest.mark.parametrize("name", PERHAPS)
def test_a_file_that_a_load_may_mean_is_possibly_dead(tmp_path: Path, name: str) -> None:
    """And so is what only such a file calls."""
    helper = OTHER.replace("return 1", "return help()") + "function help() {\n  return 1\n}\nfunction spare() {\n  return 2\n}\n"
    graph = _graph(tmp_path, {"src/other.ts": helper, "src/use.ts": PERHAPS[name]})
    assert _said(graph) == {"lonely": "perhaps_loaded", "help": "unseen_use", "spare": "confirmed"}
    reason = next((n.metadata or {})["dead_reason"] for n in graph.iter_nodes() if n.name == "lonely")
    assert "src/use.ts" in reason


@pytest.mark.parametrize("name", ["nothing_is_known", "beside_the_file"])
def test_a_load_by_an_unknown_path_puts_no_named_export_in_doubt(tmp_path: Path, name: str) -> None:
    """Else one ``require(path)`` in a generated file empties the list of a whole project."""
    files = {"src/other.ts": "export function lonely() {\n  return 1\n}\nexport const LIMIT = 5\n", "src/use.ts": PERHAPS[name]}
    assert _dead(tmp_path, files) == {"lonely": "confirmed"}


CHANGED = {
    "pushed": "all.push('./other.js')",
    "pushed_in_a_branch": "if (process.argv[2]) all.push('./other.js')",
    "put_before": "all.unshift('./other.js')",
    "written_to": "all[1] = './other.js'",
    "handed_on": "function fill(paths: string[]) { paths.push('./other.js') }\nfill(all)",
    "in_an_object": "const held = { all }\nheld.all.push('./other.js')",
    "by_a_second_name": "const same = all\nsame.push('./other.js')",
    "exported": "export { all }\nimport './fill'",
}


@pytest.mark.parametrize("written", ["['./plugins/one.js']", "[] as string[]"])
@pytest.mark.parametrize("name", CHANGED)
def test_a_list_that_code_changes_may_hold_more_paths(tmp_path: Path, name: str, written: str) -> None:
    use = f"const all = {written}\n{CHANGED[name]}\nfor (const path of all) {{\n  const m = await import(path)\n  {RUN}}}\n"
    fill = "import { all } from './use'\nall.push('./other.js')\n"
    said = _dead(tmp_path, {"src/plugins/one.ts": PLUGIN, "src/other.ts": OTHER, "src/use.ts": use, "src/fill.ts": fill})
    plugin = {} if "one" in written else {"run": "perhaps_loaded", "help": "unseen_use"}
    assert said == {"spare": "confirmed", "lonely": "perhaps_loaded"} | plugin


@pytest.mark.parametrize("where", ["there", "here"])
def test_a_list_of_another_file_may_hold_more_paths(tmp_path: Path, where: str) -> None:
    add = "all.push('./other.js')\n"
    files = {
        "src/plugins/one.ts": PLUGIN,
        "src/other.ts": OTHER,
        "src/list.ts": f"export const all = ['./plugins/one.js']\n{add if where == 'there' else ''}",
        "src/use.ts": f"import {{ all }} from './list'\n{add if where == 'here' else ''}for (const path of all) {{\n  const m = await import(path)\n  {RUN}}}\n",
    }
    assert _dead(tmp_path, files) == {"spare": "confirmed", "lonely": "perhaps_loaded"}


NOT_MEANT = {
    "another_of_two": "console.log(await import(process.argv[2] ? './one.js' : './two.js'))\n",
    "another_in_a_list": "for (const path of ['./one.js', './two.js']) console.log(await import(path))\n",
    "another_end": f"{NAME}console.log(await import(`${{name}}/index.ts`))\n",
    "another_name_behind_an_alias": "import start from '~/one'\nconsole.log([start])\n",
    "a_scheme": "import start from 'virtual:other'\nimport koa from 'npm:other'\nconsole.log([start, koa])\n",
    "a_package": "import koa from 'koa'\nimport other from 'koa/other'\nconsole.log([koa, other])\n",
    "a_name_that_is_read": f"{NAME}const {{ setup }} = await import(name)\nsetup()\n",
    "its_own_require": f"{NAME}function require(file) {{ return file }}\nconsole.log(require(name))\n",
    "a_type": "import type Start from '~/other'\nexport const all: Start[] = []\nconsole.log(all)\n",
}


@pytest.mark.parametrize("name", NOT_MEANT)
def test_a_file_that_no_load_can_mean_stays_confirmed(tmp_path: Path, name: str) -> None:
    assert _dead(tmp_path, {"src/other.ts": OTHER, "src/use.ts": NOT_MEANT[name]}) == {"lonely": "confirmed"}


def test_the_file_that_ends_most_like_the_import(tmp_path: Path) -> None:
    files = {
        "src/plugins/card.ts": OTHER.replace("lonely", "meant"),
        "src/plugins/list/index.ts": OTHER.replace("lonely", "folder"),
        "lib/card.ts": OTHER,
        "src/use.ts": "import card from '~/plugins/card'\nimport list from '~/plugins/list'\nconsole.log([card, list])\n",
    }
    assert _dead(tmp_path, files) == {"meant": "perhaps_loaded", "folder": "perhaps_loaded", "lonely": "confirmed"}


def test_an_update_sees_a_plugin_that_is_added(tmp_path: Path) -> None:
    """Its loader stays as it was."""
    repo = Repo(tmp_path / "repo")
    repo.write("package.json", '{"name": "shop"}\n')
    repo.write("src/use.ts", LOADED["a_template"])
    repo.write("src/other.ts", OTHER)
    for i in range(40):  # of a small project everything is built anew
        repo.write(f"src/more{i}.ts", "console.log(1)\n")
    for more in ([], ["--incremental", "--verbose"]):
        if more:
            repo.write("src/plugins/one.ts", PLUGIN)
        repo.commit("change")
        done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(tmp_path / "out" / "graph.db"), *more])
        assert done.exit_code == 0 and "falling back" not in done.output, done.output
    assert _said(load(tmp_path / "out" / "graph.db")) == SPARE


@pytest.mark.parametrize("path", ["app/(shop)/[id]/page.tsx", "a/{b}/c*?.ts"])
def test_a_path_with_the_signs_of_a_glob(path: str) -> None:
    assert Glob(literal(path)).matches(path) and Glob(f"{literal(path[:-4])}**").matches(path)
    assert not Glob(literal(path)).matches(path.replace("(shop)", "shop").replace("{b}", "b").replace("*?", "xy") + "x")
