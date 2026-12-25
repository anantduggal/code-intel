"""The command that runs chosen test files of a JavaScript or TypeScript project: the project's own."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Iterable
from pathlib import Path

import pytest

from code_intel.advanced import js_runner
from code_intel.advanced.tests_for import Source
from code_intel.review import ts_names
from pipeline.ts_modules import ModuleResolver

TEST = "src/cart.test.ts"
UNSAID = f"npx vitest run {TEST}"
OWN = f"CI=true npm test -- {TEST}"
WHOLE = "CI=true npm test"


def commands(paths: Iterable[str], source: Source) -> list[str]:
    """Without what their reader has to know, which stands beside them."""
    return [*js_runner.commands(paths, source)]


def _project(root: Path, files: dict[str, str]) -> Source:
    for name, text in files.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)
    modules = ModuleResolver(root, [name for name in files if name.endswith(".ts")])  # what the build writes into the graph
    return Source({"": root}, follow=lambda path, module: found.path if (found := modules.resolve(module, path)) is not None else None)


def _scripts(**scripts: str) -> str:
    return json.dumps({"scripts": scripts})


@pytest.mark.parametrize(
    ("manifest", "command"),
    [
        (_scripts(test="vitest"), OWN),
        (_scripts(test="tsc && mocha 'dist/**/*.test.js' | tap-spec"), WHOLE),  # the names would go to tap-spec
        (_scripts(test="bun test"), OWN),
        (_scripts(test='echo "Error: no test specified" && exit 1'), UNSAID),
        (_scripts(build="tsc"), UNSAID),
        ('{"scripts": ["test"]}', UNSAID),
        ("{", UNSAID),
        (None, UNSAID),
    ],
)
def test_the_projects_own_script_runs_the_file(tmp_path: Path, manifest: str | None, command: str) -> None:
    source = _project(tmp_path, {TEST: "import { cart } from './cart'\n", **({"package.json": manifest} if manifest else {})})
    assert commands([TEST], source) == [command]


@pytest.mark.parametrize(
    ("lock", "command"),
    [("pnpm-lock.yaml", "pnpm test"), ("yarn.lock", "yarn test"), ("bun.lock", "bun run test"), ("package-lock.json", "npm test --")],
)
def test_the_lock_file_says_which_package_manager(tmp_path: Path, lock: str, command: str) -> None:
    package = {"packages/a/package.json": _scripts(test="vitest run"), "packages/a/x.test.ts": "", lock: ""}
    assert commands(["packages/a/x.test.ts"], _project(tmp_path, package)) == [f"(cd packages/a && CI=true {command} x.test.ts)"]


NODE_AND_BUN = {
    "tools/a.test.mjs": "import test from 'node:test'\n",
    "b.test.ts": "import { test } from 'bun:test'\n",
    "c.test.cjs": "const { test } = require('node:test')\n",
    TEST: "// not with require('node:test') any more\nconst text = `import test from 'node:test'`\n",
}


def test_where_no_script_tests_a_file_that_imports_the_tests_of_node_or_bun_runs_with_it(tmp_path: Path) -> None:
    source = _project(tmp_path, {"package.json": _scripts(build="tsc"), **NODE_AND_BUN})
    assert commands([*NODE_AND_BUN], source) == ["node --test tools/a.test.mjs c.test.cjs", "bun test b.test.ts", UNSAID]


def test_the_projects_script_comes_first_whatever_the_file_imports(tmp_path: Path) -> None:
    """It can prepare something that the tests need, `test_a_chosen_file_that_is_wrong_makes_the_command_fail`."""
    source = _project(tmp_path, {"package.json": _scripts(test="node make.js && jest"), **NODE_AND_BUN})
    assert commands([*NODE_AND_BUN], source) == [f"CI=true npm test -- {' '.join(NODE_AND_BUN)}"]


def test_a_test_of_playwright_runs_with_it_where_the_script_starts_another_program(tmp_path: Path) -> None:
    files = {"e2e/login.spec.ts": "import { test } from '@playwright/test'\n", "src/pay.test.ts": "import { price } from './pay'\n"}
    alone, every = "npx playwright test e2e/login.spec.ts", f"CI=true npm test -- {' '.join(files)}"
    scripts = {
        "jest": [alone, "CI=true npm test -- src/pay.test.ts"],
        "playwright test": [every],
        "start-server-and-test start http://localhost:3000 e2e": [WHOLE],
    }
    for script, wanted in scripts.items():
        assert commands([*files], _project(tmp_path, {"package.json": _scripts(test=script), **files})) == wanted


OF_PLAYWRIGHT = "import { test } from '@playwright/test'\n"
OF_ITS_OWN = {
    "tests/api/fixtures.ts": "import { test as base } from '@playwright/test'\nexport const test = base.extend({})\n",
    "tests/api/links.spec.ts": "import { expect, test } from './fixtures'\n",
}


def _settings(*folders: str) -> str:
    return "\n".join(
        ["import { defineConfig } from '@playwright/test'", *(f"export default defineConfig({{ testDir: {f} }})" for f in folders)]
    )


@pytest.mark.parametrize(
    ("files", "command"),
    [
        (
            {
                "a.spec.ts": "import { expect, test } from '@shop/e2e'\nimport type { Page } from '@playwright/test'\ntest('a', expect)\n",
                "playwright.config.ts": "",
            },
            "npx playwright test a.spec.ts",
        ),
        (
            {
                "base.ts": "import { test } from '@playwright/test'\nexport const base = test.extend({})\n",
                "a.spec.ts": "import { base } from './base'\nconst it = base.extend({})\n",
                "playwright.config.ts": "",
            },
            "npx playwright test a.spec.ts",
        ),
        (
            {**OF_ITS_OWN, "playwright.config.ts": _settings("'./tests/e2e'"), "playwright.api.config.ts": _settings("'./tests/api'")},
            "npx playwright test -c playwright.api.config.ts tests/api/links.spec.ts",
        ),
        (
            {"apps/web/e2e/a.spec.ts": OF_PLAYWRIGHT, "apps/web/package.json": "{}", "playwright.config.js": _settings("'./apps/web/e2e'")},
            "npx playwright test apps/web/e2e/a.spec.ts",
        ),
        (
            {
                "base.ts": "export { expect } from '@playwright/test'\n",
                "a.spec.ts": "import { expect } from './base'\nimport { signedIn } from './session'\nsignedIn('a', expect)\n",
                "playwright.config.ts": "",
            },
            "npx playwright test a.spec.ts",
        ),
        (
            {
                "e2e/a.spec.ts": OF_PLAYWRIGHT,
                "playwright.config.ts": "export default { projects: [{ testDir: './setup' }, { name: 'all' }] }",
                "playwright-ct.config.ts": "",
            },
            "npx playwright test e2e/a.spec.ts",
        ),
        # nobody can read which files these take
        ({"e2e/a.spec.ts": OF_PLAYWRIGHT, "e2e/playwright.config.ts": _settings("E2E")}, "npx playwright test e2e/a.spec.ts"),
    ],
    ids=[
        "a test of a package that is not read",
        "a test made in the file",
        "two settings",
        "settings above the package",
        "a test under a name of its own",
        "a project without a folder",
        "a folder that is worked out",
    ],
)
def test_playwright_starts_beside_the_settings_that_take_the_file(tmp_path: Path, files: dict[str, str], command: str) -> None:
    spec = next(path for path in files if path.endswith(".spec.ts"))
    assert commands([spec], _project(tmp_path, {"package.json": _scripts(test="vitest run"), **files})) == [command]


@pytest.mark.parametrize(
    "above",
    [
        "import { chromium } from '@playwright/test'\n",
        "import { test } from 'vitest'\n" + OF_PLAYWRIGHT,
    ],
    ids=["beside a global", "beside a test of vitest"],
)
def test_a_unit_test_stays_one_that_takes_something_from_playwright(tmp_path: Path, above: str) -> None:
    files = {TEST: above + "test('it', () => 1)\n", "playwright.config.ts": ""}
    assert commands([TEST], _project(tmp_path, {"package.json": _scripts(test="jest"), **files})) == [OWN]


def test_the_fixtures_of_many_tests_are_read_once_in_the_repository_that_has_them(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Two repositories in one graph: the build says where an import leads from the top of its own one."""
    files = {**OF_ITS_OWN, "tests/api/pay.spec.ts": OF_ITS_OWN["tests/api/links.spec.ts"], "playwright.config.ts": ""}
    alone = _project(tmp_path / "shop", {"package.json": _scripts(test="vitest run"), **files})
    follow, read, read_file = alone.follow, list[str](), ts_names._read_file
    both = Source(
        {"": tmp_path, "web/": tmp_path / "shop"}, follow=lambda path, module: follow(path.removeprefix("web/"), module) if follow else None
    )
    monkeypatch.setattr(ts_names, "_read_file", lambda path, source: (read.append(path), read_file(path, source))[1])
    tests = [f"web/{path}" for path in files if path.endswith(".spec.ts")]
    assert commands(tests, both) == ["(cd web && npx playwright test tests/api/links.spec.ts tests/api/pay.spec.ts)"]
    assert sorted(read) == ["web/tests/api/fixtures.ts", *tests]


SCRIPTS = {"unit": "jest", "plain": "node test.js", "loop": "npm run test"}
TAKES = """vitest|vitest run --coverage|tsc --noEmit && vitest run|NODE_ENV=test jest --runInBand|jest --watch|mocha -r ts-node/register 'test/*.ts'
ava|tap|jasmine|tape|qunit|node -r ./prepare.cjs --test|tsx --test test/*.ts|bun test|playwright test|npx jest|yarn jest|cross-env CI=1 vitest run
dotenv -- jest|c8 --reporter lcov mocha|node --experimental-vm-modules node_modules/jest/bin/jest.js|./node_modules/.bin/mocha
ls server/*.test.js \\| xargs node --test|npm run unit|npm run unit -- --fast|yarn unit|pnpm run unit"""
OTHERS = """node test.js|node test/*.test.js|node run.cjs jest|node run.cjs --test|make test|ng test|react-scripts test|bash test.sh|echo jest|mocha-parallel
npm run plain|npm run loop|npm --prefix x run unit|node -e "require('./all')"|'an open quote"""


@pytest.mark.parametrize(("forms", "command"), [(TAKES, OWN), (OTHERS, WHOLE)], ids=["takes files", "nobody knows"])
def test_only_a_program_that_takes_files_by_its_documentation_gets_them(tmp_path: Path, forms: str, command: str) -> None:
    forms_ = [form.replace("\\", "") for form in re.split(r"(?<!\\)\||\n", forms)]
    said = {form: commands([TEST], _project(tmp_path, {TEST: "", "package.json": _scripts(**SCRIPTS, test=form)})) for form in forms_}
    assert said == {form: [command] for form in forms_}


def test_each_package_of_a_workspace_has_its_own(tmp_path: Path) -> None:
    files = {
        "package.json": _scripts(test="vitest run"),
        "packages/a b/package.json": _scripts(test="jest"),
        "packages/c/package.json": "{}",
    }
    asked = ["packages/a b/x.test.js", "packages/c/z.test.js", "packages/a b/y (1).test.js"]
    source = _project(tmp_path, {**files, **dict.fromkeys(asked, "")})
    assert commands(asked, source) == [
        r"(cd 'packages/a b' && CI=true npm test -- x.test.js 'y \(1\).test.js')",  # jest reads an expression
        "CI=true npm test -- packages/c/z.test.js",
    ]


@pytest.mark.parametrize("script", ["turbo run test", "turbo test", "npm test --workspaces", "pnpm -r test", "nx run-many -t test"])
def test_a_script_that_starts_those_of_the_packages_does_not_test_one_without(tmp_path: Path, script: str) -> None:
    files = {"package.json": _scripts(test=script), "packages/a/package.json": "{}", "packages/a/x.test.js": ""}
    source = _project(tmp_path, files)
    assert commands(["packages/a/x.test.js"], source) == ["npx vitest run packages/a/x.test.js"]


@pytest.mark.parametrize(
    ("script", "note"),
    [
        (None, f"Or, if the project uses jest: `npx jest {TEST}`"),
        ("sh a.sh `b`", "This is the whole test script: it takes no names of files, so it says nothing of a file that it does not run"),
        ("sh a.sh && make `b`", "It runs by itself, without the rest of the test script: `` sh a.sh && make `b` ``"),
    ],
    ids=["another program", "the whole script", "by itself"],
)
def test_what_the_reader_has_to_know_stands_beside_the_command(tmp_path: Path, script: str | None, note: str) -> None:
    files = {TEST: "import 'node:test'" if note.startswith("It") else "", **({"package.json": _scripts(test=script)} if script else {})}
    ((command, said),) = js_runner.commands([TEST], _project(tmp_path, files)).items()
    assert said == note and "#" not in command


#: Scripts with node alone.
REAL = {
    "nothing named": {"test": "node -r ./prepare.cjs --test"},
    "a pattern": {"test": "node --test -r ./prepare.cjs test/*.test.js"},
    "a pattern for others": {"test": "node --test -r ./prepare.cjs server/*.test.js"},
    "a step makes what is needed": {"test": "node make.js && node --test -r ./made.cjs test/*.test.js"},
    "a script before": {"pretest": "node make.js", "test": "node --test -r ./made.cjs"},
    "two suites": {"test": "npm run a && npm run b --", "a": "node --test server/*.test.js", "b": "node --test -r ./prepare.cjs"},
    "from a pipe": {"test": "ls server/*.test.js | xargs node --test -r ./prepare.cjs"},
}


@pytest.mark.skipif(not (shutil.which("node") and shutil.which("npm")), reason="node or npm is not installed")
@pytest.mark.parametrize("form", ["plain", "node:test", "node:test in a comment"])
@pytest.mark.parametrize("shape", REAL)
def test_a_chosen_file_that_is_wrong_makes_the_command_fail(tmp_path: Path, shape: str, form: str) -> None:
    """Each of two in turn. A command that passes then has run something else, or without what the script prepares."""
    ready = "globalThis.setup = true\n"

    def text(body: str) -> str:
        if form == "node:test":
            return f"require('node:test')('it', {{ skip: !globalThis.setup }}, () => {{ {body} }})\n"
        comment = "// was: require('node:test')\n" if form == "node:test in a comment" else ""
        return f"{comment}if (!globalThis.setup) process.exit(0)\n{body}\n"

    files = {
        "package.json": _scripts(**REAL[shape]),
        "prepare.cjs": ready,
        "make.js": f"require('fs').writeFileSync('made.cjs', {ready!r})\n",
        **{f"test/{name}.test.js": text(f"console.log('{name} ran')") for name in ("one", "two")},
        "server/three.test.js": "",
    }
    source = _project(tmp_path, files)
    offline = {**os.environ, "npm_config_offline": "true", "npm_config_cache": str(tmp_path / "cache")}  # a wrong command loads nothing

    def run() -> tuple[bool, str]:
        (command,) = commands(["test/one.test.js", "test/two.test.js"], source)
        done = subprocess.run(command, shell=True, cwd=tmp_path, capture_output=True, text=True, timeout=60, env=offline)
        return done.returncode == 0, command + "\n" + done.stdout + done.stderr

    passed, said = run()
    assert passed and "one ran" in said and "two ran" in said, said
    for name in ("one", "two"):
        path = tmp_path / f"test/{name}.test.js"
        right = path.read_text()
        path.write_text(text("throw new Error('it is wrong')"))
        passed, said = run()
        assert not passed, said
        path.write_text(right)


ROUTE = "app/[slug]/(shop)/page.test.js"  # folders of a route, as several web frameworks name them


@pytest.mark.parametrize(
    ("script", "given"),
    [
        ("jest", r"'app/\[slug\]/\(shop\)/page.test.js'"),
        ("npx playwright test", r"'app/\[slug\]/\(shop\)/page.test.js'"),
        ("vitest run", f"'{ROUTE}'"),
    ],
)
def test_a_name_that_the_program_would_read_as_a_pattern_stands_for_itself(tmp_path: Path, script: str, given: str) -> None:
    source = _project(tmp_path, {ROUTE: "", "package.json": _scripts(test=script)})
    assert commands([ROUTE], source) == [f"CI=true npm test -- {given}"]


@pytest.mark.skipif(not (shutil.which("node") and shutil.which("npm")), reason="node or npm is not installed")
@pytest.mark.parametrize("route", [ROUTE, "app/[slug]/page.test.js", "app/[[...slug]]/page.test.js"])
@pytest.mark.parametrize("scripts", [{"test": "node --test"}, {}], ids=["the script", "by itself"])
def test_a_test_in_the_folder_of_a_route_runs_and_is_red_where_it_is_wrong(tmp_path: Path, scripts: dict[str, str], route: str) -> None:
    for body, status in (("", 0), ("; throw new Error('it is wrong')", 1)):
        text = f"require('node:test')('it', () => {{ console.log('it ran'){body} }})\n"
        (command,) = commands([route], _project(tmp_path, {route: text, "package.json": _scripts(**scripts)}))
        done = subprocess.run(command, shell=True, cwd=tmp_path, capture_output=True, text=True, timeout=60)
        assert (done.returncode, "it ran" in done.stdout) == (status, True), f"{command}\n{done.stdout}{done.stderr}"


#: Scripts whose last command is a program of which nobody knows what it does with the names behind it.
NO_NAMES = {
    "a pattern": ({"test": "node test/*.test.js"}, "node", True),
    "one file": ({"test": "node all.js"}, "node", True),
    "one that looks at its arguments and runs another": ({"test": "node run.js"}, "node", True),
    "with options": ({"test": "node --no-warnings -r ./prepare.cjs all.js"}, "node --no-warnings -r ./prepare.cjs", False),
    "behind another command": ({"test": "node make.js && NODE_ENV=test node all.js --fast"}, "NODE_ENV=test node", True),
    "through another script": ({"test": "npm run unit", "unit": "node -r ./prepare.cjs all.js"}, "node -r ./prepare.cjs", False),
    "a line of code": ({"test": "node -r ./prepare.cjs -e \"require('./all.js')\""}, "node -r ./prepare.cjs", False),
    "not node": ({"test": "sh all.sh"}, "node --test", True),
}
CHOSEN = {"one": "test/one.test.js", "two": "test/two.test.js"}


@pytest.mark.parametrize("shape", NO_NAMES)
def test_where_nobody_knows_that_the_names_arrive_each_file_runs_by_itself(tmp_path: Path, shape: str) -> None:
    scripts, before, _ = NO_NAMES[shape]
    source = _project(tmp_path, {"package.json": _scripts(**scripts), **dict.fromkeys(CHOSEN.values(), "import 'node:test'")})
    assert commands([*CHOSEN.values()], source) == [f"{before} {name}" for name in CHOSEN.values()]


@pytest.mark.skipif(not (shutil.which("node") and shutil.which("npm")), reason="node or npm is not installed")
@pytest.mark.parametrize("shape", NO_NAMES)
def test_of_two_files_that_run_by_themselves_the_wrong_one_makes_its_command_fail(tmp_path: Path, shape: str) -> None:
    scripts, _, always = NO_NAMES[shape]
    needs = "" if always else "if (!globalThis.setup) process.exit(0)\n"

    def text(body: str) -> str:
        return f"{needs}require('node:test')('it', () => {{ {body} }})\n"

    files = {
        "package.json": _scripts(**scripts),
        "prepare.cjs": "globalThis.setup = true\n",
        "run.js": "console.log(process.argv.length); require('./test/two.test.js')\n",
        **{path: text(f"console.log('{name} ran')") for name, path in CHOSEN.items()},
    }
    source = _project(tmp_path, files)

    def run() -> dict[str, tuple[bool, list[str]]]:
        done = [
            subprocess.run(c, shell=True, cwd=tmp_path, capture_output=True, text=True, timeout=60)
            for c in commands(CHOSEN.values(), source)
        ]
        return {name: (one.returncode == 0, re.findall(r"\w+ ran", one.stdout)) for name, one in zip(CHOSEN, done, strict=True)}

    assert run() == {name: (True, [f"{name} ran"]) for name in CHOSEN}
    for name, path in CHOSEN.items():
        (tmp_path / path).write_text(text("throw new Error('it is wrong')"))
        assert {each: passed for each, (passed, _) in run().items()} == {each: each != name for each in CHOSEN}
        (tmp_path / path).write_text(files[path])


def test_the_file_that_the_script_names_runs_with_the_whole_script(tmp_path: Path) -> None:
    source = _project(tmp_path, {"package.json": _scripts(test="node make.js && node test/all.js"), "test/all.js": "", "test/one.js": ""})
    assert commands(["test/all.js"], source) == ["CI=true npm test"]
