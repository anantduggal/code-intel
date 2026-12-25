"""What a configuration names by its path is used, though no code of the project says so (pipeline/config_paths.py)."""

import json
import subprocess
import tracemalloc
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import graph_dir
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from code_intel.tests.differential import Repo, build
from code_intel.tests.graph_fixture import build_graph
from pipeline.config_paths import config_paths
from pipeline.globs import Glob
from pipeline.tsconfig import strip_jsonc

pytest.importorskip("tree_sitter_typescript")

STEPS = "export async function up(db: any) { return db }\nexport async function down(db: any) { return db }\n"
SETUP = "export default async function setup() { return 1 }\n"
MAIN = {"src/main.ts": "console.log(1)\n", "src/forgotten.ts": "export function forgotten() { return 1 }\n"}


def _package(**fields: object) -> str:
    return json.dumps({"name": "shop", "main": "src/main.ts", **fields}, indent=2) + "\n"


WORKFLOW, STEPS_OF = ".github/workflows/ci.yml", "jobs:\n  test:\n    steps:\n"
MAY_BE = "perhaps_loaded"  # listed as possibly dead, with the line that names it
NOT_NAMED = "file_not_imported"  # what is said of a file that nothing names
USED = {
    "ormconfig.json": {"ormconfig.json": '{"type": "postgres", "migrations": ["src/migrations/*.ts"]}\n', "src/migrations/one.ts": STEPS},
    "a field of package.json": {"package.json": _package(jest={"globalSetup": "./config/setup.ts"}), "config/setup.ts": SETUP},
    ".mocharc.json": {".mocharc.json": '{\n  // before all\n  "require": ["./config/setup.ts"],\n}\n', "config/setup.ts": SETUP},
    ".mocharc without an ending": {".mocharc": '{"require": "./config/setup.ts"}\n', "config/setup.ts": SETUP},
    "under the key file": {".mocharc.json": '{"file": ["./config/setup.ts"]}\n', "config/setup.ts": SETUP},
    "YAML": {".mocharc.yml": "require:\n  - ./config/setup.ts\n", "config/setup.ts": SETUP},
    "YAML with tags": {"serve.yaml": "root: !Ref Root\nstart: !File config/setup.ts\n", "config/setup.ts": SETUP},
    "a script's argument": {"package.json": _package(scripts={"migrate": "kysely migrate --folder src/migrations"}), "src/migrations/one.ts": STEPS},
    "a script's option": {"package.json": _package(scripts={"migrate": "kysely migrate --folder='src/migrations'"}), "src/migrations/one.ts": STEPS},
    "a script's file": {"package.json": _package(scripts={"dev": "NODE_ENV=dev wrangler dev config/setup.ts && echo done"}), "config/setup.ts": SETUP},
    "what a script that runs is given": {"package.json": _package(scripts={"seed": "tsx src/main.ts config/setup.ts"}), "config/setup.ts": SETUP},
    "<rootDir>": {"jest.config.json": '{"globalSetup": "<rootDir>/config/setup.ts"}\n', "config/setup.ts": SETUP},
    "without its ending": {"package.json": _package(jest={"globalSetup": "./config/setup"}), "config/setup.ts": SETUP},
    "from the folder of the configuration": {
        "packages/api/jest.config.json": '{"globalSetup": "./config/setup.ts"}\n',
        "packages/api/config/setup.ts": SETUP,
    },
    "rootDir": {"package.json": _package(jest={"rootDir": "src", "globalSetup": "<rootDir>/config/setup.ts"}), "src/config/setup.ts": SETUP},
    "from rootDir": {"jest.config.json": '{"rootDir": "src", "setupFiles": ["./config/setup.ts"]}\n', "src/config/setup.ts": SETUP},
    "beside a package that the code imports": {
        "jest.config.json": '{"setupFiles": ["dotenv/config", "./config/setup.ts"]}\n', "src/env.ts": "import 'dotenv/config'\n", "config/setup.ts": SETUP,
    },
    "under the name of a module that the code imports": {
        "plugins.json": '[{"path": "./config/setup.ts"}]\n', "src/env.ts": "import path from 'path'\nconsole.log(path.sep)\n", "config/setup.ts": SETUP,
    },
    "an option of what runs a file": {"package.json": _package(scripts={"dev": "node --loader ./config/setup.ts src/main.ts"}), "config/setup.ts": SETUP},
    "an option of a tool that is run": {
        "package.json": _package(scripts={"test": "node --inspect-brk node_modules/.bin/jest --globalSetup ./config/setup.ts"}), "config/setup.ts": SETUP,
    },
    "one of several": {"package.json": _package(scripts={"test": "mocha -r ts-node/register,./config/setup.ts"}), "config/setup.ts": SETUP},
    "in a variable": {"package.json": _package(scripts={"dev": "NODE_OPTIONS='--import=./config/setup.ts' next dev"}), "config/setup.ts": SETUP},
    ".mocharc that begins with a comment": {".mocharc": '// before all\n{"require": "./config/setup.ts"}\n', "config/setup.ts": SETUP},
    "with a mark of its encoding": {"jest.config.json": '\ufeff{"globalSetup": "./config/setup.ts"}\n', "config/setup.ts": SETUP},
    "YAML with an anchor": {"run.yaml": "a: &a\n  start: config/setup.ts\nb: *a\nc: !!int x\nd: =\n", "config/setup.ts": SETUP},
    "from the root": {"tools/jest.json": '{"globalSetup": "config/setup.ts"}\n', "config/setup.ts": SETUP},
    "a command of a container": {"docker-compose.yml": "services:\n  api:\n    command: node -r ./config/setup.ts dist/main.js\n", "config/setup.ts": SETUP},
    "a command by its words": {
        "docker-compose.yml": "services:\n  api:\n    build: ./api\n    command: [node, -r, ./config/setup.ts, dist/main.js]\n",
        "api/config/setup.ts": SETUP,
    },
    "a command in a command": {
        "docker-compose.yml": "services:\n  api:\n    command: sh -c \"npm run migrate && node -r ./config/setup.ts dist/main.js\"\n",
        "config/setup.ts": SETUP,
    },
    "a command where the service is built": {
        "docker-compose.yml": "services:\n  api:\n    build: ./api\n    command: node -r ./config/setup.ts dist/main.js\n",
        "api/config/setup.ts": SETUP,
    },
    "a command on what is built there": {
        "docker-compose.yml": "services:\n  api:\n    build: ./api\n    command: node -r ./dist/config/setup.js dist/main.js\n",
        "api/package.json": '{"name": "api"}\n',
        "api/tsconfig.json": '{"compilerOptions": {"outDir": "dist", "rootDir": "src"}}\n',
        "api/src/config/setup.ts": SETUP,
    },
    "a command that goes up from there": {
        "docker-compose.yml": "services:\n  api:\n    build: ./api\n    command: node -r ../config/setup.ts dist/main.js\n",
        "config/setup.ts": SETUP,
    },
    "a command where the build has its context": {
        "docker-compose.yml": "services:\n  api:\n    build:\n      context: ./api\n    command: node -r ./config/setup.ts dist/main.js\n",
        "api/config/setup.ts": SETUP,
    },
    "a step of a workflow": {WORKFLOW: STEPS_OF + "    - run: npx vitest --reporter ./config/setup.ts\n", "config/setup.ts": SETUP},
    "one line of several": {
        WORKFLOW: STEPS_OF + "    - run: |\n        npm ci\n        npx vitest \\\n          --reporter=./config/setup.ts\n",
        "config/setup.ts": SETUP,
    },
    "after cd on a line of its own": {
        WORKFLOW: STEPS_OF + "    - run: |\n        cd packages/x\n        npx vitest --reporter ./config/setup.ts\n",
        "packages/x/config/setup.ts": SETUP,
    },
    "after two cd": {
        WORKFLOW: STEPS_OF + "    - run: cd packages && cd x && npx vitest --reporter ./config/setup.ts\n",
        "packages/x/config/setup.ts": SETUP,
    },
    "after cd in brackets": {
        WORKFLOW: STEPS_OF + "    - run: (cd packages/x && npx mocha -r ./config/setup.ts); echo done\n",
        "packages/x/config/setup.ts": SETUP,
    },
    "after brackets that went elsewhere": {
        "package.json": _package(scripts={"test": "(cd src && npm run build) && mocha -r ./config/setup.ts"}),
        "config/setup.ts": SETUP,
    },
    "after cd in a script": {"package.json": _package(scripts={"test": "cd packages/x && mocha -r ./config/setup.ts"}), "packages/x/config/setup.ts": SETUP},
    "before a sign that is glued": {"package.json": _package(scripts={"test": "mocha -r ./config/setup.ts; echo done"}), "config/setup.ts": SETUP},
    "after cd, an entry of its own": {
        ".gitlab-ci.yml": "test:\n  script:\n  - cd packages/x\n  - npx vitest --reporter ./config/setup.ts\n",
        "packages/x/config/setup.ts": SETUP,
    },
    "in the folder of the step": {
        WORKFLOW: STEPS_OF + "    - run: npx vitest --reporter ./config/setup.ts\n      working-directory: packages/x\n",
        "packages/x/config/setup.ts": SETUP,
    },
    "in the folder of all steps": {
        WORKFLOW: "defaults:\n  run:\n    working-directory: packages/x\n" + STEPS_OF + "    - run: npx vitest --reporter ./config/setup.ts\n",
        "packages/x/config/setup.ts": SETUP,
    },
    "nodemon": {"nodemon.json": '{"exec": "node -r ./config/setup.ts dist/main.js"}\n', "config/setup.ts": SETUP},
    "lint-staged": {".lintstagedrc.json": '{"*.ts": ["prettier --write", "eslint --rulesdir ./config/setup.ts"]}\n', "config/setup.ts": SETUP},
    "a target of nx": {
        "project.json": '{"targets": {"test": {"options": {"command": "vitest run --reporter ./config/setup.ts"}}}}\n',
        "config/setup.ts": SETUP,
    },
    "a task": {"Taskfile.yml": "tasks:\n  test:\n    cmds:\n      - npx vitest --reporter ./config/setup.ts\n", "config/setup.ts": SETUP},
    "a file with a sign in its folder": {"package.json": _package(scripts={"test": "mocha -r ./src/@app/setup.ts"}), "src/@app/setup.ts": SETUP},
    "a file in a folder in brackets": {"package.json": _package(scripts={"test": "mocha -r ./src/[id]/setup.ts"}), "src/[id]/setup.ts": SETUP},
    "what the build writes": {
        "ormconfig.json": '{"migrations": ["dist/migrations/*.js"]}\n',
        "tsconfig.json": '{"compilerOptions": {"outDir": "dist", "rootDir": "src"}}\n',
        "src/migrations/one.ts": STEPS,
    },
}  # fmt: skip
UNUSED = {
    "a key": {"suppressions.json": '{"config/setup.ts": {"no-console": {"count": 1}}}\n'},
    "tsconfig": {"tsconfig.json": '{"compilerOptions": {}, "include": ["config"], "files": ["config/setup.ts"]}\n'},
    "a tsconfig without options": {"tsconfig.build.json": '{"extends": "./tsconfig.json", "files": ["config/setup.ts"]}\n'},
    "what is left out": {
        ".eslintrc.json": '{"ignorePatterns": ["config/setup.ts"], "overrides": [{"excludedFiles": "config/setup.ts"}]}\n'
    },
    "a list of a package manager": {"package-lock.json": '{"packages": {"a": {"resolved": "config/setup.ts"}}}\n'},
    "what npm reads": {"package.json": _package(files=["config/setup.ts"], sideEffects=["./config/setup.ts"])},
    "what a linter looks at": {".oxlintrc.json": '{"overrides": [{"files": ["config/setup.ts"], "rules": {}}], "include": ["config"]}\n'},
    "a file that is run": {
        "package.json": _package(
            scripts={"seed": "NODE_ENV=dev node --import tsx config/setup.ts --all", "again": "tsx watch ./config/setup.ts"}
        )
    },
    "what a shell says": {WORKFLOW: STEPS_OF + '    - run: echo "see config/setup.ts" && echo config/setup.ts\n'},
    "a file that a command runs": {WORKFLOW: STEPS_OF + "    - run: node --import tsx config/setup.ts --all\n"},
    "a sentence": {"notes.json": '{"text": "see config/setup.ts for more"}\n'},
    "a broken file": {"broken.json": '{"a": "config/setup.ts"\n', "broken.yaml": "a: [config/setup.ts\n"},
}


def _verdicts(graph: KnowledgeGraph) -> dict[str, tuple[str | None, str]]:
    marks = {n.name: n.metadata or {} for n in graph.iter_nodes() if n.kind.value == "Function"}
    return {name: (m.get("dead_detail") or m.get("dead_status"), m.get("dead_reason", "")) for name, m in marks.items()}


#: The folder of a service or of a step, of which the project uses files itself: that a configuration names the folder keeps nothing in it
IN_USE = {
    f"{folder}/{name}": text
    for folder in ("api", "packages/x")
    for name, text in {"main.ts": "import { b } from './b'\nb()\n", "b.ts": "export const b = () => 1\n"}.items()
}


@pytest.mark.parametrize("form", USED)
def test_what_a_configuration_names_may_be_in_use(tmp_path: Path, form: str) -> None:
    found = _verdicts(build_graph(tmp_path, {"package.json": _package(), **MAIN, **IN_USE, **USED[form]}))
    assert found.pop("b")[0] == "alive"
    assert found.pop("forgotten")[0] == NOT_NAMED
    assert found and {status for status, _ in found.values()} == {MAY_BE}
    said = next(name for name in USED[form] if not name.endswith(".ts"))
    assert all(f"is named in {said}:" in reason for _, reason in found.values())


@pytest.mark.parametrize("form", UNUSED)
def test_a_file_that_is_only_listed_is_not(tmp_path: Path, form: str) -> None:
    found = _verdicts(build_graph(tmp_path, {"package.json": _package(), **MAIN, "config/setup.ts": SETUP, **UNUSED[form]}))
    assert found["setup"][0] == found["forgotten"][0] == NOT_NAMED


def test_a_glob_over_all_sources_keeps_nothing(tmp_path: Path) -> None:
    sources = {
        "src/main.ts": "import { used } from './cart'\nused()\n",
        "src/cart.ts": "export function used() {}\nexport function spare() {}\n",
        "src/forgotten.ts": "export function forgotten() { return 1 }\n",
    }
    found = _verdicts(build_graph(tmp_path, {"package.json": _package(scripts={"lint": "eslint 'src/**/*.ts'"}), **sources}))
    assert (found["used"][0], found["spare"][0]) == ("alive", "confirmed")
    assert found["forgotten"][0] == NOT_NAMED


def test_an_update_sees_the_line_come_and_go(tmp_path: Path) -> None:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "out" / "graph.db"

    def built(*mode: str) -> str | None:
        result = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), *mode])
        assert result.exit_code == 0, result.output
        return _verdicts(load_graph(db.parent))["setup"][0]

    for path, text in {"package.json": _package(), **MAIN, "config/setup.ts": SETUP}.items():
        repo.write(path, text)
    repo.commit("base")
    assert built() == NOT_NAMED
    repo.write("jest.config.json", '{"globalSetup": "./config/setup.ts"}\n')
    repo.commit("named")
    assert built("--incremental") == MAY_BE
    repo.write("jest.config.json", "{}\n")
    repo.commit("no more")
    assert built("--incremental") == NOT_NAMED


PAGE = "export default function Home() { return <main /> }\nexport function generateMetadata() { return {} }\n"


def test_a_frontend_in_a_repository_of_its_own(tmp_path: Path) -> None:
    """Its configurations count from its own folder. An update after one of them changed says what a build says, also of the pages
    that a framework loads."""
    shop, web, db = Repo(tmp_path / "shop"), Repo(tmp_path / "web"), tmp_path / "out" / "graph.db"
    files = {
        "package.json": _package(dependencies={"next": "15.0.0"}),
        "jest.config.json": '{"globalSetup": "./config/setup.ts"}\n',
        **MAIN,
        "config/setup.ts": SETUP,
        "config/spare.ts": "export function spare() { return 1 }\n",
        "app/page.tsx": PAGE,
    }
    shop.write("main.py", "print(1)\n")
    shop.write("tools.json", '{"run": "config/spare.ts"}\n')  # no file of this repository
    shop.commit("base")
    for path, text in files.items():
        web.write(path, text)
    web.commit("base")

    def built(*mode: str) -> dict[str, tuple[str | None, str]]:
        args = ["build", "--repo", str(shop.path), "--frontend", str(web.path), "--db", str(db), *mode]
        result = CliRunner().invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert "Incremental build failed" not in result.output
        return _verdicts(load_graph(db.parent))

    first = built()
    assert first["setup"][0] == MAY_BE and "is named in frontend/jest.config.json:" in first["setup"][1]
    assert first["spare"][0] == first["forgotten"][0] == NOT_NAMED
    assert first["generateMetadata"][0] == "alive"
    web.write("jest.config.json", "{}\n")
    web.commit("no more")
    then = built("--incremental")
    assert then["setup"][0] == NOT_NAMED
    assert then["generateMetadata"] == first["generateMetadata"]


def test_an_update_goes_once_through_what_a_configuration_says(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each update reads them all: the text of a file without comments was gone through by the character, and a glob was held against
    every file of the project. An update of umami took a fifth longer."""
    cleaned: list[str] = []
    asked: list[str] = []
    strip, matches = strip_jsonc, Glob.matches
    monkeypatch.setattr("pipeline.config_paths.strip_jsonc", lambda text: cleaned.append(text) or strip(text))
    monkeypatch.setattr(Glob, "matches", lambda self, path: asked.append(path) or matches(self, path))
    files = {
        **{f"public/words{n}.json": json.dumps({"of": "https://shop.example/a.b", "n": n}) for n in range(20)},
        "tool.jsonc": '{"run": "src/run.ts"} // by hand\n',
        "tool.json": json.dumps({"all": "src/**", "jobs": "jobs/*.sql", "none": "gone/**/*.ts"}),
    }
    sources = [*(f"src/s{n}.ts" for n in range(500)), "jobs/one.ts", "src/run.ts"]
    for path, text in {**files, **dict.fromkeys(sources, "")}.items():
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    assert {one.text for one in config_paths([("", tmp_path)], sources)} == {"src/run.ts", "src/**"}
    assert cleaned == [files["tool.jsonc"]]
    assert len(asked) == 2  # one file is enough to know that src/** means some, and jobs/*.sql can only mean what is in jobs


def test_only_what_can_mean_a_source_file_is_handed_on(tmp_path: Path) -> None:
    """A project holds thousands of versions, links and names in such files, and what a path means is a question to every file."""
    texts = ["1.2.3", "#/components/schemas/Cart", "application/json", "src/gone.ts", "**/dist/**", "src/*.sql", "src/cart", "src/c*.ts"]
    (tmp_path / "tool.json").write_text(json.dumps([{"at": text} for text in texts]))
    (tmp_path / "src").mkdir()
    (tmp_path / "src/cart.ts").touch()
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    assert [one.text for one in config_paths([("", tmp_path)], ["src/cart.ts"])] == ["src/cart", "src/c*.ts"]


ODD = {
    "itself in it": "a: &a\n  - *a\n",
    "itself under a key": "a: &a\n  b: *a\n",
    "a number that is none": 'a: !!int ""\n',
    "a choice that is none": "a: !!bool perhaps\n",
    "a time that is none": "a: !!timestamp soon\n",
    "a command with a no-break space": "run: npx vitest --reporter\u00a0./config/setup.ts\n",
    "a command with a form feed": 'run: "npx vitest --reporter\\f./config/setup.ts"\n',
    "ten times ten times ..": "".join(f"a{n}: &a{n} [{', '.join([f'*a{n - 1}'] * 10 if n else ['x'] * 10)}]\n" for n in range(12)),
}


@pytest.mark.parametrize("text", ODD.values(), ids=ODD)
def test_an_odd_file_ends_no_build(tmp_path: Path, text: str) -> None:
    deep = '{"a": ' * 5000 + "1" + "}" * 5000
    files = {
        **MAIN,
        "package.json": _package(),
        "odd.yaml": text,
        "deep.json": deep,
        "jest.config.json": '{"globalSetup": "./config/setup.ts"}\n',
        "config/setup.ts": SETUP,
    }
    assert _verdicts(build_graph(tmp_path, files))["setup"][0] == MAY_BE


def test_a_file_that_names_many_folders_asks_for_no_others(tmp_path: Path) -> None:
    """What a build looks for is looked at again by every update: the workspace of a monorepo may not note each folder in each other one."""
    noted = {}
    for name, command in (("without", "test"), ("with", "npx jest --config libs/l{0}/jest.config.ts --out dist/libs/l{0} --verbose")):
        repo, db = Repo(tmp_path / name), tmp_path / "out" / name / "graph.db"
        projects = {f"l{i}": {"root": f"libs/l{i}", "sourceRoot": f"libs/l{i}/src", "command": command.format(i)} for i in range(50)}
        repo.write("workspace.json", json.dumps({"projects": projects}, indent=2))
        for i in range(50):
            repo.write(f"libs/l{i}/src/index.ts", f"export const v{i} = {i}\n")
            repo.write(f"libs/l{i}/jest.config.ts", "export default {}\n")
        repo.commit("base")
        build(repo.path, db, incremental=False)
        noted[name] = set(json.loads((graph_dir(db) / "manifest.json").read_text())["read_files"])
    assert noted["with"] == noted["without"]


def test_a_long_list_costs_what_is_in_it(tmp_path: Path) -> None:
    """Each text got a copy of its list: 20,000 words took 3.2 GB."""
    (tmp_path / "words.json").write_text(json.dumps([f"src/w{n}.png" for n in range(20_000)]))
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    tracemalloc.start()
    try:
        assert config_paths([("", tmp_path)], ["src/cart.ts"]) == []
        assert tracemalloc.get_traced_memory()[1] < 60_000_000
    finally:
        tracemalloc.stop()
