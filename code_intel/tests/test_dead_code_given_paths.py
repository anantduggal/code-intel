"""What a package loads from a path that the project gives it is used, though no code of the project calls it (pipeline/handed_over.py)."""

import json
import re
from collections.abc import Mapping
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.review.snapshot import build_graph
from code_intel.tests.differential import Repo, build, load, stored_db_diff
from pipeline.languages.ts_calls import TsCallTracer

STEPS = "export async function up(db: any) {\n  await db.go()\n}\nexport async function down(db: any) {\n  await db.back()\n}\n"
JOB = "export default async function send(job: any) {\n  return job\n}\n"
PATH = "import path from 'node:path'\n"
OTHER = "export default function lonely() {\n  return 1\n}\nexport function down() {\n  return 2\n}\n"

#: a package -> the project that gives it a path
GIVEN = {
    "@fastify/autoload": {
        "src/app.ts": f"{PATH}import autoLoad from '@fastify/autoload'\nexport function app(fastify: any) {{\n"
        "  fastify.register(autoLoad, { dir: path.join(__dirname, 'routes') })\n}\n",
        "src/main.ts": "import fastify from 'fastify'\nimport { app } from './app'\napp(fastify())\n",
        "src/routes/items.ts": "export default async function items(fastify: any) {\n  fastify.get('/items', async () => [])\n}\n",
    },
    "kysely": {
        "src/migrate.ts": f"{PATH}import {{ promises as fs }} from 'node:fs'\nimport {{ FileMigrationProvider, Migrator }} from 'kysely'\n"
        "const migrationFolder = path.join(__dirname, 'migrations')\n"
        "const m = new Migrator({ db: null as any, provider: new FileMigrationProvider({ fs, path, migrationFolder }) })\nawait m.migrateToLatest()\n",
        "src/migrations/one.ts": STEPS,
    },
    "umzug": {
        "src/migrate.ts": "import { Umzug } from 'umzug'\nconst u = new Umzug({ migrations: { glob: 'migrations/*.ts' }, logger: console })\nawait u.up()\n",
        "migrations/one.ts": STEPS,
    },
    "typeorm": {
        "src/data.ts": "import { DataSource } from 'typeorm'\n"
        "const data = new DataSource({ type: 'postgres', entities: ['src/entity/*.ts'], migrations: [`${__dirname}/migration/*{.ts,.js}`] })\n"
        "await data.initialize()\n",
        "src/entity/order.ts": "import { Entity } from 'typeorm'\n@Entity()\nexport class Order {}\n",
        "src/migration/one.ts": "export class One1700000000000 {\n  async up(q: any) {\n    await q.go()\n  }\n  async down(q: any) {\n    await q.back()\n  }\n}\n",
    },
    "yargs": {
        "src/cli.ts": "import yargs from 'yargs'\nyargs(process.argv).commandDir('cmds').parse()\n",
        "src/cmds/add.ts": "export const command = 'add'\nexport function handler(argv: any) {\n  console.log(argv)\n}\n",
    },
    "bullmq": {
        "src/worker.ts": f"{PATH}import {{ Worker }} from 'bullmq'\nnew Worker('mail', path.join(__dirname, 'send.js'))\n",
        "src/send.ts": JOB,
    },
    "piscina": {
        "src/pool.ts": "import Piscina from 'piscina'\nconst p = new Piscina({ filename: new URL('./work.mjs', import.meta.url).href })\nawait p.run(1)\n",
        "src/work.mjs": "export default function work(n) {\n  return n\n}\n",
    },
    "graphile-worker": {
        "src/run.ts": "import { run } from 'graphile-worker'\nawait run({ connectionString: process.env.DB, taskDirectory: `${__dirname}/tasks` })\n",
        "src/tasks/hello.ts": JOB,
    },
    "bree": {
        "src/jobs.ts": f"{PATH}import Bree from 'bree'\nconst bree = new Bree({{ root: path.resolve('src/jobs'), jobs: ['mail'] }})\nawait bree.start()\n",
        "src/jobs/mail.ts": JOB,
    },
    "through a function": {
        "src/db.ts": f"{PATH}import {{ Umzug }} from 'umzug'\n"
        "export function migrator(dir: string) {\n  return new Umzug({ migrations: { glob: path.join(dir, '*.ts') }, logger: console })\n}\n",
        "src/main.ts": f"{PATH}import {{ migrator }} from './db'\nawait migrator(path.join(__dirname, 'migrations')).up()\n",
        "src/migrations/one.ts": STEPS,
    },
    "through two functions": {
        "src/db.ts": "import { Umzug } from 'umzug'\n"
        "export const migrator = (glob: string) => new Umzug({ migrations: { glob }, logger: console })\n"
        "export function all(dir: string) {\n  return migrator(`${dir}/*.ts`)\n}\n",
        "src/main.ts": "import { all } from './db'\nawait all('src/migrations').up()\n",
        "src/migrations/one.ts": STEPS,
    },
    "one file that is imported, too": {
        "src/worker.ts": f"{PATH}import {{ Worker }} from 'bullmq'\nimport {{ queue }} from './jobs/mail'\n"
        "new Worker(queue, path.join(__dirname, 'jobs/mail.js'))\n",
        "src/jobs/mail.ts": f"export const queue = 'mail'\n{JOB}",
    },
}


#: What a file exports for a tool, which may load the files or only read them -> the names that may be in use
SETTINGS = {
    "a_folder_of_migrations": (
        {"knexfile.ts": "export default { client: 'pg', migrations: { directory: './migrations' } }\n", "migrations/one.ts": STEPS},
        {"up", "down"},
    ),
    "one_file_each": (
        {
            "playwright.config.ts": "import { defineConfig } from '@playwright/test'\n"
            "export default defineConfig({ globalSetup: require.resolve('./config/begin'), globalTeardown: import.meta.resolve('./config/end.ts') })\n",
            "config/begin.ts": JOB,
            "config/end.ts": JOB.replace("send", "end"),
        },
        {"send", "end"},
    ),
    "a_linter_that_reads_them": (
        {
            "eslint.config.js": "const rules = [{ files: ['src/legacy/**/*.ts'], rules: {} }]\nmodule.exports = rules\n",
            "src/legacy/tax.ts": "export function tax() {\n  return 1\n}\n",
        },
        {"tax"},
    ),
    "through_a_name": (
        {
            "vitest.config.ts": "import { defineConfig } from 'vitest/config'\n"
            "const config = defineConfig({ test: { coverage: { exclude: ['src/tax.ts'] } } })\nexport default config\n",
            "src/tax.ts": "export function tax() {\n  return 1\n}\n",
        },
        {"tax"},
    ),
}


@pytest.mark.parametrize("name", SETTINGS)
def test_what_a_tools_settings_name_may_be_in_use(tmp_path: Path, name: str) -> None:
    files, loaded = SETTINGS[name]
    said = _said(_graph(tmp_path, files | {"lib/other.ts": OTHER}))
    assert {symbol.split("@")[0]: how for symbol, how in said.items() if "other.ts" not in symbol} == dict.fromkeys(
        loaded, "perhaps_loaded"
    )
    assert LONELY.items() <= said.items()


BUILT = {  # the tsconfig says that dist is written from src
    "a_glob": "entities: ['dist/**/*.entity.js']",
    "a_glob_from_here": "entities: ['./dist/shop/*.entity{.ts,.js}']",
    "a_file": "entities: [path.join(__dirname, '../dist/shop/order.entity.js')]",
    "from_the_built_file": "entities: [`${__dirname}/**/*.entity{.ts,.js}`]",
}


@pytest.mark.parametrize("name", BUILT)
def test_a_path_into_the_build_means_its_sources(tmp_path: Path, name: str) -> None:
    files = {
        "tsconfig.json": '{"compilerOptions": {"rootDir": "./src", "outDir": "./dist"}}\n',
        "src/data.ts": f"{PATH}import {{ DataSource }} from 'typeorm'\nconst data = new DataSource({{ {BUILT[name]} }})\nawait data.initialize()\n",
        "src/shop/order.entity.ts": "export class Order {}\n",
        "src/shop/other.ts": OTHER,
    }
    assert _said(_graph(tmp_path, files)) == {"lonely@src/shop/other.ts": "confirmed", "down@src/shop/other.ts": "confirmed"}


@pytest.mark.parametrize(
    "directory",
    ["my dist", "/".join(["я" * 80] * 2)],
    ids=["blank", "160-cyrillic-letters"],
)
def test_an_output_folder_with_a_blank_or_multibyte_names_still_means_its_sources(tmp_path: Path, directory: str) -> None:
    output_path = json.dumps(f"{directory}/a.js", ensure_ascii=False)
    graph = _graph(
        tmp_path,
        {
            "tsconfig.json": json.dumps({"compilerOptions": {"rootDir": "./src", "outDir": f"./{directory}"}}, ensure_ascii=False),
            "src/data.ts": f"import {{ DataSource }} from 'typeorm'\nnew DataSource({{ entities: [{output_path}] }})\n",
            "src/a.ts": "export class A {}\n",
            "src/other.ts": OTHER,
        },
    )
    assert _said(graph) == {"lonely@src/other.ts": "confirmed", "down@src/other.ts": "confirmed"}


@pytest.mark.parametrize(
    "text",
    [
        "<svg><g/></svg>",
        "icons/" + "é" * 145 + "/a.js",
        "dist/" + "a/" * 150 + "a.js",
        "/".join(["中" * 75] * 4),
        "/".join(["中" * 74] * 3 + ["中" * 73, "a"]),
    ],
    ids=["markup", "long-component-in-bytes", "long-path-in-characters", "300-chinese-letters", "long-path-in-bytes"],
)
def test_non_paths_are_not_asked_of_the_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    ask = TsCallTracer.of_settings
    looked_up = []

    def note(self, path, question, value):
        if question == "sources":
            looked_up.append(value)
            return []
        return ask(self, path, question, value)

    monkeypatch.setattr(TsCallTracer, "of_settings", note)
    _graph(
        tmp_path,
        {"src/data.ts": f"import {{ DataSource }} from 'typeorm'\nnew DataSource({{ value: {json.dumps(text, ensure_ascii=False)} }})\n"},
    )
    assert looked_up == []


def _graph(tmp_path: Path, files: dict[str, str]) -> KnowledgeGraph:
    names = "@fastify/autoload @nestjs/typeorm @playwright/test fastify kysely knex umzug typeorm yargs bullmq piscina graphile-worker bree vite vitest tailwindcss".split()
    config = {"package.json": json.dumps({"name": "shop", "type": "module", "dependencies": dict.fromkeys(names, "1")}) + "\n"}
    for path, text in (config | files).items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    return build_graph(tmp_path, sorted(config | files))


def _said(graph: KnowledgeGraph) -> dict[str, str]:
    kinds = (NodeKind.CLASS, NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CONSTANT)
    listed = [n for n in graph.iter_nodes() if n.kind in kinds and (n.metadata or {}).get("dead_status") in ("dead", "suspected")]
    # That no code imports the file, or nobody takes its default, says that no package here is given it either. For these tests that is the same
    details = {n.id: re.sub("^(file_not_imported|offered)$", "confirmed", (n.metadata or {}).get("dead_detail", "")) for n in listed}
    return {n.id.split(":", 1)[1].rsplit(":", 1)[0] + "@" + n.file_path: details[n.id] for n in listed}


LONELY = {"lonely@lib/other.ts": "confirmed", "down@lib/other.ts": "confirmed"}


@pytest.mark.parametrize("package", GIVEN)
def test_what_a_package_loads_is_used(tmp_path: Path, package: str) -> None:
    assert _said(_graph(tmp_path, GIVEN[package] | {"lib/other.ts": OTHER})) == LONELY


@pytest.mark.parametrize("package", ["umzug", "bullmq", "bree", "kysely"])
def test_the_same_call_of_the_projects_own_function_gives_nothing_away(tmp_path: Path, package: str) -> None:
    """``import { Umzug } from "./own"``: it is seen what that does."""
    own = (
        "export class Own {\n  constructor(...given: any[]) {\n    console.log(given.length)\n  }\n"
        "  async up() {}\n  async start() {}\n  async migrateToLatest() {}\n}\n"
    )
    names = {"umzug": "Umzug", "bullmq": "Worker", "bree": "Bree", "kysely": "FileMigrationProvider, Migrator"}[package]
    exports = "".join(f"export {{ Own as {name} }}\n" for name in names.split(", ")) + "export default Own\n"
    files = {path: text.replace(f"from '{package}'", "from './own'") for path, text in GIVEN[package].items()} | {
        "src/own.ts": own + exports
    }
    said = _said(_graph(tmp_path, files))
    confirmed = {name.split("@")[0] for name, how in said.items() if how == "confirmed"}
    assert ("down" if package in ("umzug", "kysely") else "send") in confirmed


def test_the_reason_names_the_place(tmp_path: Path) -> None:
    graph = _graph(tmp_path, GIVEN["umzug"])
    assert (
        next((n.metadata or {})["alive_reason"] for n in graph.iter_nodes() if n.name == "down")
        == "alive_reference: is given to umzug in src/migrate.ts:2"
    )


SOURCES = {
    "src/main.ts": "import { cart } from '@/shop/cart'\nconsole.log(cart())\n",
    "src/shop/cart.ts": "export function cart() {\n  return 1\n}\nexport function spare() {\n  return 2\n}\n",
    "src/shop/old.ts": "export function old() {\n  return 3\n}\n",
}
ALIAS = {
    "by_its_name": "alias: { '@': path.resolve(__dirname, './src') }",
    "in_a_list": "alias: [{ find: '@', replacement: path.resolve(__dirname, './src') }]",
    "by_a_pattern": "alias: [{ find: /^@\\/(.*)/, replacement: path.resolve(__dirname, './src/$1') }, { find: /^@\\//, replacement: `${__dirname}/src/` }]",
}


@pytest.mark.parametrize("name", ALIAS)
def test_an_alias_gives_nothing_away(tmp_path: Path, name: str) -> None:
    config = f"{PATH}import {{ defineConfig }} from 'vite'\nexport default defineConfig({{ resolve: {{ {ALIAS[name]} }} }})\n"
    assert _said(_graph(tmp_path, SOURCES | {"vite.config.ts": config})) == {
        "spare@src/shop/cart.ts": "confirmed",
        "old@src/shop/old.ts": "confirmed",
    }


def test_an_alias_for_one_file_gives_nothing_away(tmp_path: Path) -> None:
    config = f"{PATH}import {{ defineConfig }} from 'vite'\nexport default defineConfig({{ resolve: {{ alias: {{ react: path.resolve(__dirname, 'src/shim.ts') }} }} }})\n"
    files = {
        "vite.config.ts": config,
        "src/shim.ts": "export function useIt() {\n  return 1\n}\nexport function never() {\n  return 2\n}\n",
    }
    use = "import { useIt } from 'react'\nconsole.log(useIt())\n"
    assert _said(_graph(tmp_path, files | {"src/main.ts": use})) == {"never@src/shim.ts": "confirmed"}


def _entity(name: str, other: str = "") -> str:
    imports = "import { Entity, ManyToOne } from 'typeorm'\n" + (f"import {{ {other} }} from './{other.lower()}.entity'\n" if other else "")
    return f"{imports}@Entity()\nexport class {name} {{\n  {f'@ManyToOne(() => {other}) {other}: {other}' if other else 'id = 1'}\n}}\n"


ROUTES = {path: text for path, text in GIVEN["@fastify/autoload"].items() if "routes" not in path}
ROUTE = "export default async function route(f: any) {\n  f.get('/items', async () => [])\n}\n"
HELPER = "export function helper() {\n  return 1\n}\nexport function spare() {\n  return 2\n}\n"
USES_IT = f"import {{ helper }} from './helper'\nconsole.log(helper())\n{ROUTE}"
ENTITIES = {"order.entity.ts": _entity("Order", "Item"), "item.entity.ts": _entity("Item")}
#: Folders and globs of which the project imports some files itself -> what may be loaded, and what is dead all the same
MIXED = {
    "routes_and_a_helper": (
        ROUTES | {"src/routes/a.ts": USES_IT, "src/routes/b.ts": ROUTE, "src/routes/helper.ts": HELPER, "src/routes/old.ts": OTHER},
        {"route@src/routes/a.ts", "route@src/routes/b.ts", "lonely@src/routes/old.ts", "down@src/routes/old.ts"},
        {"spare@src/routes/helper.ts"},
    ),
    "one_route_and_a_helper": (
        ROUTES | {"src/routes/a.ts": USES_IT, "src/routes/helper.ts": HELPER},
        {"route@src/routes/a.ts"},
        {"spare@src/routes/helper.ts"},
    ),
    "a_route_with_something_for_others": (
        ROUTES
        | {
            "src/routes/a.ts": f"export const schema = 1\n{ROUTE}export function spare() {{\n  return 1\n}}\n",
            "src/routes/b.ts": ROUTE,
            "src/client.ts": "import { schema } from './routes/a'\nconsole.log(schema)\n",
        },
        {"route@src/routes/a.ts", "route@src/routes/b.ts"},
        {"spare@src/routes/a.ts"},
    ),
    "a_job_that_is_run_by_hand_too": (
        GIVEN["bree"]
        | {f"src/jobs/{name}.ts": JOB.replace("send", name) for name in ("clean", "count")}
        | {"src/main.ts": "import clean from './jobs/clean'\nawait clean(1)\n"},
        {"send@src/jobs/mail.ts", "count@src/jobs/count.ts"},
        set(),
    ),
    "a_part_of_the_file_name": (
        {
            "src/app.ts": "import { TypeOrmModule } from '@nestjs/typeorm'\n"
            "console.log(TypeOrmModule.forRoot({ type: 'postgres', entities: [__dirname + '/**/*.entity{.ts,.js}'] }))\n",
            **{f"src/shop/{name}": text for name, text in ENTITIES.items()},
        },
        {"Order@src/shop/order.entity.ts"},
        set(),
    ),
    "the_file_uses_that_package": (
        {
            "src/data.ts": "import { DataSource } from 'typeorm'\nawait new DataSource({ type: 'postgres', entities: ['src/shop/*.ts'] }).initialize()\n",
            "src/shop/other.ts": OTHER,
            **{f"src/shop/{name}": text for name, text in ENTITIES.items()},
        },
        {"Order@src/shop/order.entity.ts"},
        {"lonely@src/shop/other.ts", "down@src/shop/other.ts"},
    ),
    "all_sources_for_a_tool_that_reads_them": (
        SOURCES
        | {
            "tailwind.config.ts": "export default { content: ['./src/**/*.{ts,tsx}'], theme: {} }\n",
            "src/main.ts": "import { cart } from './shop/cart'\nconsole.log(cart())\n",
            "src/shop/other.ts": OTHER,
        },
        set(),
        {"spare@src/shop/cart.ts", "old@src/shop/old.ts", "lonely@src/shop/other.ts", "down@src/shop/other.ts"},
    ),
    "a_default_that_the_project_takes_itself": (
        {
            "tailwind.config.ts": "export default { content: ['./lib/**/*.{ts,tsx}'], theme: {} }\n",
            "src/main.ts": "import one from '../lib/one'\nconsole.log(one(1), import('../lib/two'))\n",
            **{f"lib/{name}.ts": JOB.replace("send", name) for name in ("one", "two", "three", "four")},
        },
        set(),
        {"three@lib/three.ts", "four@lib/four.ts"},
    ),
}


@pytest.mark.parametrize("name", MIXED)
def test_a_folder_that_the_project_uses_itself_too(tmp_path: Path, name: str) -> None:
    files, loaded, dead = MIXED[name]
    assert _said(_graph(tmp_path, files)) == dict.fromkeys(loaded, "perhaps_loaded") | dict.fromkeys(dead, "confirmed")


NO_PATH = {
    "a_word": "import { run } from 'umzug'\nrun({ kind: 'lib', name: 'one' })\n",
    "an_address": "import { get } from 'umzug'\nget('/lib/other.ts')\nget('https://a.example/lib/other.ts')\n",
    "a_module_of_node": "import fs from 'node:fs'\nimport path from 'node:path'\nconsole.log(fs.readFileSync(path.join(__dirname, '../lib/other.ts')))\n",
    "the_platform": "console.log('./lib/other.ts', '../lib/other.ts')\n",
    "another_place": "import { run } from 'umzug'\nrun({ dir: './jobs' })\n",
}


@pytest.mark.parametrize("name", NO_PATH)
def test_what_is_no_path_for_a_package(tmp_path: Path, name: str) -> None:
    said = _said(_graph(tmp_path, {"src/use.ts": NO_PATH[name], "lib/other.ts": OTHER, "lib/more.ts": "import './other'\n"}))
    assert {n: how for n, how in said.items() if "other.ts" in n} == LONELY


def test_an_update_sees_a_migration_that_is_added(tmp_path: Path) -> None:
    repo = Repo(tmp_path / "repo")
    for path, text in (GIVEN["through a function"] | {"package.json": '{"name": "shop", "dependencies": {"umzug": "1"}}\n'}).items():
        repo.write(path, text)
    for i in range(40):  # of a small project everything is built anew
        repo.write(f"lib/more{i}.ts", "console.log(1)\n")
    for more in ([], ["--incremental", "--verbose"]):
        if more:
            repo.write("src/migrations/two.ts", STEPS)
        repo.commit("change")
        done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(tmp_path / "out" / "graph.db"), *more])
        assert done.exit_code == 0 and "falling back" not in done.output, done.output
        assert _said(load(tmp_path / "out" / "graph.db")) == {}


MIGRATOR = 'import path from "path"\nimport { Umzug } from "umzug"\n\nexport function migrator(dir: string): void { %s }\n'
BETWEEN = 'import { migrator } from "./make"\n\nexport function begin(folder: string): void { %s }\n'
START = 'import { %s } from "./%s"\n\nexport function start(): void { %s("%s") }\n'
GIVES, GLOB = "new Umzug({ migrations: { glob: dir } })", "migrations/*.ts"
#: Edits of a body in another file than the call that gives it a path: the body before and after, and what the call gives.
BEGINS = {
    "the parameter itself": ("dir.length", GIVES, GLOB),
    "it ends": (GIVES, "dir.length", GLOB),
    "a text with it": (
        "const glob = `${dir}/*.ts`; log(glob)",
        "const glob = `${dir}/*.ts`; new Umzug({ migrations: { glob } })",
        "migrations",
    ),
    "a path made with it": (
        'const glob = path.join(dir, "*.ts"); log(glob)',
        'const glob = path.join(dir, "*.ts"); new Umzug({ migrations: { glob } })',
        "migrations",
    ),
    "options that hold it": (
        "const options = { migrations: { glob: dir } }; log(options)",
        "const options = { migrations: { glob: dir } }; new Umzug(options)",
        GLOB,
    ),
    "a function that is given back": ("log(dir)", f"return () => {GIVES}", GLOB),
}


MIGRATION = "export function up() { return 1 }\n"


def _in_use(tmp_path: Path, files: dict[str, str], *edits: Mapping[str, str | None]) -> list[str]:
    """Why the migration is in use at first and after each edit (None: the file goes), by an update that leaves what a whole build does."""
    repo, updated = Repo(tmp_path / "repo"), tmp_path / "updated" / "graph.db"
    rest = {
        "package.json": '{"name": "shop", "dependencies": {"umzug": "3.0.0"}}\n',
        "src/main.ts": 'import { start } from "./start"\n\nstart()\n',
    }
    for file, text in (rest | files | {f"src/pad{n}.ts": f"export const pad{n} = {n}\n" for n in range(9)}).items():
        repo.write(file, text)
    repo.commit("shop")
    build(repo.path, updated, incremental=False)
    said = [_why_in_use(updated)]
    for number, edit in enumerate(edits):
        for file, text in edit.items():
            if text is None:
                (repo.path / file).unlink()
            else:
                repo.write(file, text)
        repo.git("add", "-A")
        assert "Incremental build complete" in build(repo.path, updated, incremental=True)
        fresh = tmp_path / f"fresh{number}" / "graph.db"
        build(repo.path, fresh, incremental=False)
        assert stored_db_diff(updated, fresh) == ""
        said.append(_why_in_use(updated))
    return said


def _why_in_use(db: Path) -> str:
    graph = load(db)
    found = (graph.get_node(f"{folder}migrations/one.ts:up:Function") for folder in ("", "db/", "app/"))
    return next((str((up.metadata or {}).get("alive_reason", "")) for up in found if up is not None), "")


@pytest.mark.parametrize("over", ["", "over a file between"], ids=["next to it", "over a file between"])
@pytest.mark.parametrize("name", BEGINS)
def test_an_edit_of_the_body_that_gives_a_path_to_a_package(tmp_path: Path, name: str, over: str) -> None:
    """The call stands in a file that the edit does not read again. What it gives is noted there, whatever becomes of it."""
    before, after, given = BEGINS[name]
    start = START % (("begin", "between", "begin", given) if over else ("migrator", "make", "migrator", given))
    files = {"src/make.ts": MIGRATOR % before, "src/start.ts": start} | ({"src/between.ts": BETWEEN % "migrator(folder)"} if over else {})
    was, now = _in_use(tmp_path, files | {"migrations/one.ts": MIGRATION}, {"src/make.ts": MIGRATOR % after})
    assert ("is given to umzug" in was, "is given to umzug" in now) == (GIVES in before, GIVES not in before)


def test_a_file_between_that_begins_to_give_on(tmp_path: Path) -> None:
    files = {
        "src/make.ts": MIGRATOR % GIVES,
        "src/between.ts": BETWEEN % "folder.length",
        "src/start.ts": START % ("begin", "between", "begin", GLOB),
    }
    was, now = _in_use(tmp_path, files | {"migrations/one.ts": MIGRATION}, {"src/between.ts": BETWEEN % "migrator(folder)"})
    assert "is given to umzug" not in was and "is given to umzug in src/make.ts" in now


VALUED = {
    "taken apart": 'export const { go } = migrator("migrations/*.ts")',
    "a constant": 'export const go = migrator("migrations/*.ts")',
    "a constant of it": 'const all = migrator("migrations/*.ts")\nexport const go = all.go',
}


@pytest.mark.parametrize("reads", [False, True], ids=["the body alone", "the body and a reader"])
@pytest.mark.parametrize("name", VALUED)
def test_a_call_whose_file_the_update_looks_into_for_its_value(tmp_path: Path, name: str, reads: bool) -> None:
    """Who reads ``go`` depends on what it is made with, so its file is walked for that alone: its notes are not made by this."""
    make = 'import { Umzug } from "umzug"\n\nexport function migrator(dir: string): { go: number } { %s; return { go: 1 } }\n'
    use = 'import { go } from "./start"\n\nexport function use() { return %s }\n'
    files = {
        "src/make.ts": make % "log(dir)",
        "src/start.ts": f'import {{ migrator }} from "./make"\n\n{VALUED[name]}\n',
        "src/use.ts": use % "1",
        "src/main.ts": 'import { use } from "./use"\n\nuse()\n',
        "migrations/one.ts": MIGRATION,
    }
    was, now = _in_use(tmp_path, files, {"src/make.ts": make % GIVES} | ({"src/use.ts": use % "go"} if reads else {}))
    assert "is given to umzug" not in was and "is given to umzug" in now


STARTS = 'import {{ Umzug }} from "umzug"\n{more}\nexport function start(): void {{ new Umzug({{ migrations: {{ path: {path} }} }}) }}\n'
#: Files that name a folder which is not there yet, and the migration that comes in it.
FOLDERS: dict[str, tuple[dict[str, str], str]] = {
    "a glob": ({"src/start.ts": STARTS.format(more="", path='"migrations/*.ts"')}, "migrations/one.ts"),
    "a path with a slash": ({"src/start.ts": STARTS.format(more="", path='"db/migrations"')}, "db/migrations/one.ts"),
    "a word": ({"src/start.ts": STARTS.format(more="", path='"migrations"')}, "migrations/one.ts"),
    "a word through a function": (
        {"src/make.ts": MIGRATOR % GIVES, "src/start.ts": START % ("migrator", "make", "migrator", "migrations")},
        "migrations/one.ts",
    ),
    "a word of another file": (
        {
            "config/paths.ts": 'export const DIR = "migrations"\n',
            "src/start.ts": STARTS.format(more='import { DIR } from "../config/paths"\n', path="DIR"),
        },
        "migrations/one.ts",
    ),
}


@pytest.mark.parametrize("name", FOLDERS)
def test_a_folder_that_a_text_names_comes_later_and_goes(tmp_path: Path, name: str) -> None:
    """Nobody imports a folder: who named it notes that it asked for the folders near it."""
    files, migration = FOLDERS[name]
    before, there, gone = _in_use(tmp_path, files, {migration: MIGRATION}, {migration: None})
    assert "is given to umzug" in there and before == gone == ""


def test_a_package_that_comes_nearer_has_folders_of_its_own(tmp_path: Path) -> None:
    """The word means the folder in the package around the file. No folder comes, but the package does."""
    files = {
        "app/src/jobs/start.ts": STARTS.format(more="", path='"migrations"'),
        "app/migrations/one.ts": MIGRATION,
        "src/main.ts": 'import { start } from "../app/src/jobs/start"\n\nstart()\n',
    }
    package = '{"name": "app", "dependencies": {"umzug": "3.0.0"}}\n'
    was, now, then = _in_use(tmp_path, files, {"app/package.json": package}, {"app/package.json": None})
    assert "is given to umzug" in now and was == then == ""


def test_another_version_in_a_package_json_is_an_update(tmp_path: Path) -> None:
    """What the folders near a file are asks for the package around it, as an import does: an update asks that again."""
    files = {"app/src/start.ts": STARTS.format(more="", path='"migrations"'), "app/package.json": '{"name": "app", "version": "1.0.0"}\n'}
    _in_use(
        tmp_path,
        files,
        {"app/package.json": '{"name": "app", "version": "1.0.1"}\n'},
        {"package.json": '{"name": "shop", "version": "2"}\n'},
    )


def test_only_who_asked_for_a_folder_is_read_again_when_one_comes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    walked: list[str] = []
    walk = TsCallTracer._walk
    monkeypatch.setattr(TsCallTracer, "_walk", lambda self, m: walked.append(m.path.removeprefix("frontend/")) or walk(self, m))
    files = {"src/start.ts": STARTS.format(more="", path='"migrations"')}
    repo, updated = Repo(tmp_path / "repo"), tmp_path / "updated" / "graph.db"
    for file, text in (
        files
        | {
            "src/main.ts": 'import { start } from "./start"\n\nstart()\n',
            **{f"src/pad{n}.ts": f"export const pad{n} = {n}\n" for n in range(9)},
        }
    ).items():
        repo.write(file, text)
    repo.commit("shop")
    build(repo.path, updated, incremental=False)
    walked.clear()
    repo.write("migrations/one.ts", MIGRATION)
    assert "Incremental build complete" in build(repo.path, updated, incremental=True)
    assert sorted(walked) == ["migrations/one.ts", "src/start.ts"]
