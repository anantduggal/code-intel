"""What a report says how to run its tests can be run: each language by its own runner, as the project has it. Each row is a repository with two
commits and a graph built at its head; the comment on a pull request and the terminal have to say the same."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.cli_graph.render import Out, render_report
from code_intel.pr.markdown import render_markdown
from code_intel.tests.test_changed_fields import _changed

GO = {
    "pay/pay.go": "package pay\n\nfunc Price(x int) int { return x * 2 }\n",
    "pay/pay_test.go": 'package pay\n\nimport "testing"\n\nconst want = 2\n\nfunc TestPrice(t *testing.T) {\n\tif Price(1) != want {\n\t\tt.Fatal("no")\n\t}\n}\n',
}
RUST = {
    "src/lib.rs": "pub fn price(x: i32) -> i32 {\n    x * 2\n}\n",
    "tests/pay.rs": "mod common;\n\nuse shop::price;\n\n#[test]\nfn prices() {\n    assert_eq!(price(1), 2);\n}\n",
    "tests/common/mod.rs": "pub const WANT: i32 = 2;\n",
}
CARGO = '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n'
TS = {
    "pay.ts": "export function price(x: number) {\n  return x * 2;\n}\n",
    "pay.test.ts": 'import { price } from "./pay";\n\nit("doubles", () => {\n  if (price(1) !== 2) throw new Error("no");\n});\n',
}
PYTHON = {
    "pay.py": "def price(x):\n    return x * 2\n",
    "tests/test_pay.py": "from pay import price\n\n\ndef test_price():\n    assert price(1) == 2\n",
}


SUITE = """package pay

import (
	"testing"

	"github.com/stretchr/testify/suite"
)

type PaySuite struct{ suite.Suite }

func (s *PaySuite) TestPrice() { s.Equal(2, Price(1)) }

func TestPaySuite(t *testing.T) { suite.Run(t, new(PaySuite)) }
"""
TWO_TESTS = """use shop::price;

fn want() -> i32 {
    2
}

const CASES: [i32; 1] = [1];

#[test]
fn prices() {
    assert_eq!(price(1), want());
}

#[test]
fn table() {
    assert_eq!(CASES.len(), 1);
}
"""


def _under(folder: str, files: dict[str, str]) -> dict[str, str]:
    return {f"{folder}/{path}": text for path, text in files.items()}


#: The files, the one that changes, the edit, and the command.
RUNNERS = {
    "go": ({"go.mod": "module shop\n\ngo 1.22\n", **GO}, "pay/pay.go", ("x * 2", "x * 3"), "go test ./pay -run '^(TestPrice)$'"),
    "typescript, a test of Playwright with settings of its own": (
        {
            "package.json": '{"scripts": {"test": "vitest run"}, "imports": {"#api/*": "./tests/api/*"}}',
            "pay.ts": TS["pay.ts"],
            "playwright.api.config.ts": "export default { testDir: './tests/api' };\n",
            "tests/api/fixtures.ts": "import { test as base } from '@playwright/test';\n\nexport const test = base.extend({});\n",
            "tests/api/pay.spec.ts": "import { price } from '../../pay';\nimport { test } from '#api/fixtures.ts';\n\ntest('doubles', () => {\n  price(1);\n});\n",
        },
        "pay.ts",
        ("x * 2", "x * 3"),
        "npx playwright test -c playwright.api.config.ts tests/api/pay.spec.ts",
    ),
    "go, a module in a folder": (
        _under("server", {"go.mod": "module shop\n\ngo 1.22\n", **GO}),
        "server/pay/pay.go",
        ("x * 2", "x * 3"),
        "(cd server && go test ./pay -run '^(TestPrice)$')",
    ),
    "go, an integration file excluded by default": (
        _under(
            "server", {"go.mod": "module shop\n\ngo 1.22\n", **GO, "pay/pay_test.go": "//go:build integration\n\n" + GO["pay/pay_test.go"]}
        ),
        "server/pay/pay.go",
        ("x * 2", "x * 3"),
        "(cd server && go test ./pay -tags integration -run '^(TestPrice)$')",
    ),
    "go, a method is a test of a suite": (
        {"go.mod": "module shop\n\ngo 1.22\n", **GO, "pay/pay_test.go": SUITE},
        "pay/pay.go",
        ("x * 2", "x * 3"),
        "go test ./pay",
    ),
    "go, only the test is edited": (
        {"go.mod": "module shop\n\ngo 1.22\n", **GO},
        "pay/pay_test.go",
        ("want = 2", "want = 3"),
        "go test ./pay",
    ),
    "rust, two tests are edited and one is reached": (
        {"Cargo.toml": CARGO, **RUST, "tests/pay.rs": TWO_TESTS},
        "tests/pay.rs",
        ("    2\n}\n\nconst CASES: [i32; 1] = [1]", "    3\n}\n\nconst CASES: [i32; 1] = [2]"),
        "cargo test --test pay",
    ),
    "rust": ({"Cargo.toml": CARGO, **RUST}, "src/lib.rs", ("x * 2", "x * 3"), "cargo test --test pay -- prices"),
    "rust, a test file gated on a feature": (
        {"Cargo.toml": CARGO + "\n[features]\nfull = []\n", **RUST, "tests/pay.rs": '#![cfg(feature = "full")]\n' + RUST["tests/pay.rs"]},
        "src/lib.rs",
        ("x * 2", "x * 3"),
        "cargo test --test pay --features full -- prices",
    ),
    "rust, a named target gated in Cargo.toml": (
        {
            "Cargo.toml": CARGO
            + """autotests = false
[features]
full = []

[[test]]
name = "pay-flow"
path = "tests/pay.rs"
required-features = ["full"]

[[test]]
name = "ordinary"
path = "tests/ordinary.rs"
""",
            **RUST,
            "tests/ordinary.rs": "#[test]\nfn ordinary() {}\n",
        },
        "src/lib.rs",
        ("x * 2", "x * 3"),
        "cargo test --test pay-flow --features full -- prices",
    ),
    "rust, a crate in a folder": (
        {"Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n', **_under("crates/shop", {"Cargo.toml": CARGO, **RUST})},
        "crates/shop/src/lib.rs",
        ("x * 2", "x * 3"),
        "cargo test --manifest-path crates/shop/Cargo.toml --test pay -- prices",
    ),
    "rust, what the tests share": (
        {"Cargo.toml": CARGO, **RUST},
        "tests/common/mod.rs",
        ("WANT: i32 = 2;\n", "WANT: i32 = 2;\n\npub fn more() {}\n"),
        "cargo test",
    ),
    "typescript, a package of a workspace that has mocha": (
        {
            "package.json": '{"workspaces": ["packages/*"], "scripts": {"test": "npm test --workspaces"}}\n',
            "package-lock.json": "{}\n",
            **_under("packages/shop", {"package.json": '{"name": "shop", "scripts": {"test": "mocha -r tsx"}}\n', **TS}),
        },
        "packages/shop/pay.ts",
        ("x * 2", "x * 3"),
        "(cd packages/shop && CI=true npm test -- pay.test.ts)",
    ),
    "python": (PYTHON, "pay.py", ("x * 2", "x * 3"), "python -m pytest tests/test_pay.py"),
}


def _said(report: dict[str, Any], capsys: pytest.CaptureFixture[str]) -> tuple[list[str], list[str]]:
    """The commands in the comment and in the terminal."""
    page = render_markdown(report).partition("#### Suggested tests")[2]
    render_report(Out(), report, 15)
    shown = capsys.readouterr().out.partition("Tests to run:")[2]
    return page.partition("```bash\n")[2].partition("\n```")[0].splitlines(), [line.strip() for line in shown.splitlines()[1:]]


@pytest.mark.parametrize("name", RUNNERS)
def test_the_command_is_the_one_of_the_projects_own_runner(tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str) -> None:
    files, path, edit, command = RUNNERS[name]
    _, report = _changed(tmp_path, files, path, edit)
    assert _said(report, capsys) == ([command], [command])


@pytest.mark.parametrize("extension", ["js", "ts"])
def test_only_an_edited_test_still_has_a_command(tmp_path: Path, capsys: pytest.CaptureFixture[str], extension: str) -> None:
    path = f"src/pay.test.{extension}"
    files = {
        "package.json": '{"type": "module", "scripts": {"test": "node --test"}}',
        path: "import test from 'node:test';\nimport assert from 'node:assert/strict';\ntest('price', () => assert.equal(2 + 2, 4));\n",
    }
    _, report = _changed(tmp_path, files, path, ("2 + 2", "3 + 1"))
    assert report["tests"] == [path] and report["changed"] == []
    command = f"CI=true npm test -- {path}"
    assert _said(report, capsys) == ([command], [command])


@pytest.mark.parametrize(
    ("scripts", "test_source", "command"),
    [
        (
            {"test": "npm run test:unit -- --run && npm run test:e2e", "test:unit": "vitest src", "test:e2e": "playwright test"},
            "import { test } from 'vitest';",
            "CI=true npm exec -- vitest --run src/pay.test.ts",
        ),
        (
            {
                "test": "npm run test:unit -- --run && npm run test:e2e",
                "test:unit": "npm run prepare && NODE_ENV=unit vitest src",
                "test:e2e": "playwright test",
            },
            "import { test } from 'vitest';",
            "CI=true npm run prepare && CI=true NODE_ENV=unit npm exec -- vitest --run src/pay.test.ts",
        ),
        (
            {"test": "npm run build && node --test 'dist/*.test.js'", "build": "tsc"},
            "import test from 'node:test';",
            "CI=true npm run build && CI=true node --test dist/pay.test.js",
        ),
        (
            {"test": "npm run build && node --test 'dist/*.test.js'", "build": "node build.mjs"},
            "import test from 'node:test';",
            "CI=true npm run build && CI=true node --test dist/generated-pay.test.js",
        ),
    ],
    ids=["unit-then-browser", "unit-with-setup-and-environment", "build-then-compiled-tests", "build-with-explicit-copy"],
)
def test_the_report_preserves_the_script_selection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    scripts: dict[str, str],
    test_source: str,
    command: str,
) -> None:
    files = {
        "package.json": json.dumps({"type": "module", "scripts": scripts}),
        "tsconfig.json": '{"compilerOptions":{"rootDir":"src","outDir":"dist","module":"NodeNext"}}',
        "build.mjs": "import {copyFileSync as copy} from 'node:fs';\ncopy('src/pay.test.ts', 'dist/generated-pay.test.js');\n",
        "src/pay.ts": "export function price(x: number) { return 2 * x; }\n",
        "src/pay.test.ts": test_source + "\nimport { price } from './pay.js';\ntest('unit price', () => price(2));\n",
    }
    _, report = _changed(tmp_path, files, "src/pay.ts", ("2 * x", "x * 2"))
    assert report["tests"] == ["src/pay.test.ts"]
    assert _said(report, capsys) == ([command], [command])


def test_the_report_runs_vitest_in_the_package_that_declares_it(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    files = {
        "package.json": '{"name": "parent"}',
        "app.py": "def health(): return True\n",
        "frontend/package.json": '{"scripts":{"test:unit":"vitest run"},"devDependencies":{"vitest":"5.1.2"}}',
        "frontend/src/pay.ts": "export function price(x: number) { return 2 * x; }\n",
        "frontend/src/pay.test.ts": "import { test } from 'vitest';\nimport { price } from './pay';\ntest('unit price', () => price(2));\n",
    }
    _, report = _changed(tmp_path, files, "frontend/src/pay.ts", ("2 * x", "x * 2"))
    assert report["tests"] == ["frontend/src/pay.test.ts"]
    command = "(cd frontend && CI=true npm run test:unit -- src/pay.test.ts)"
    assert _said(report, capsys) == ([command], [command])


def test_what_its_reader_has_to_know_stands_outside_of_what_is_copied(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    adapter, report = _changed(tmp_path, TS, "pay.ts", ("x * 2", "x * 3"))
    command, note = "npx vitest run pay.test.ts", "Or, if the project uses jest: `npx jest pay.test.ts`"
    assert report["test_commands"]["notes"] == {command: note}
    assert _said(report, capsys) == ([command], [command, note]) and f"```\n\n{note}\n" in render_markdown(report)
    asked = ["tests-for", "price", "--db", str(adapter.path), "--repo", str(tmp_path / "repo")]
    only = CliRunner().invoke(cli, [*asked, "--command"])
    assert (only.stdout, only.stderr) == (f"{command}\n", f"{note}\n")
    said = json.loads(CliRunner().invoke(cli, [*asked, "--json"]).stdout)
    assert (said["commands"], said["notes"]) == ([command], {command: note})
    assert f"Run:\n  {command}\n{note}\n" in CliRunner().invoke(cli, asked).stdout


def test_a_test_in_a_language_without_a_runner_is_named_and_has_no_command(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _, report = _changed(tmp_path, {"tests/pay.c": "int main(void) { return 0; }\n"}, "tests/pay.c", ("return 0", "return 1"))
    assert _said(report, capsys) == ([], ["by hand: tests/pay.c"]) and "to run by hand: `tests/pay.c`" in render_markdown(report)


def test_a_go_tag_fits_the_host_that_runs_the_suggested_command(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GOOS", "darwin")
    monkeypatch.setenv("GOARCH", "arm64")
    files = {
        "go.mod": "module shop\n\ngo 1.22\n",
        **GO,
        "pay/pay_test.go": "//go:build (darwin && alpha) || (linux && beta)\n\n" + GO["pay/pay_test.go"],
    }
    _, report = _changed(tmp_path, files, "pay/pay.go", ("x * 2", "x * 3"))
    command = "go test ./pay -tags alpha -run '^(TestPrice)$'"
    assert _said(report, capsys) == ([command], [command])


def test_an_edited_rust_file_retains_its_build_gate(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = "tests/pay.rs"
    files = {"Cargo.toml": CARGO + "\n[features]\nfull = []\n", **RUST, path: '#![cfg(feature = "full")]\n' + RUST[path]}
    _, report = _changed(tmp_path, files, path, ("price(1), 2", "price(2), 4"))
    command = "cargo test --test pay --features full"
    assert report["tests"] == [path]
    assert _said(report, capsys) == ([command], [command])


def test_what_a_test_reads_is_no_test(tmp_path: Path) -> None:
    _, report = _changed(tmp_path, {**PYTHON, "tests/data/orders.json": "[1]\n"}, "tests/data/orders.json", ("1", "2"))
    assert report["tests"] == []


def test_a_long_command_stays_one_line_and_says_how_many_files_it_leaves_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    tests = {f"tests/test_pay_{n:02}.py": PYTHON["tests/test_pay.py"] for n in range(27)}
    _, report = _changed(tmp_path, {"pay.py": PYTHON["pay.py"], **tests}, "pay.py", ("x * 2", "x * 3"))
    page, shown = _said(report, capsys)
    assert page == [f"python -m pytest {' '.join(report['tests'][:25])}"] == shown[-1:] and len(report["tests"]) == 27
    assert "…and 2 more test files" in render_markdown(report)


@pytest.mark.parametrize(
    ("path", "body", "keep"),
    [
        ("orders.ts", "export const orders = [{id: 1}] as const;", False),
        ("items.js", "module.exports = [1];", False),
        ("config.js", "export default {count: 1};", False),
        ("local.js", "const items = [1]; export default items;", False),
        ("named.js", "const items = [1]; export { items as data };", False),
        ("typed.ts", "import type { Order } from './types'; export const items: Order[] = [1];", False),
        ("negative.js", "module.exports = [-1];", False),
        ("checked.ts", "import { Order } from './types'; export default [1] satisfies Order[];", False),
        ("plain.js", "module.exports = `item1`;", False),
        ("common.js", "exports.orders = [1];", False),
        ("short.js", "const id = 1; module.exports = [{id}];", False),
        ("strict.js", "'use strict'; module.exports = [1];", False),
        ("empty.js", "module.exports = [undefined]; // 1", False),
        ("types.ts", "interface Order { id: number } type Id = number; export const id: Id = 1;", False),
        ("tag.js", "export default test`1`;", True),
        ("get.js", "module.exports = {get test() { return 1; }};", True),
        ("key.js", "module.exports = {[run()]: 1};", True),
        ("new.js", "export default new Suite(1);", True),
        ("nodeunit.js", "module.exports = {sum: require('./sum')}; // 1", True),
        ("mixed.ts", "import { Order, register } from './suite'; export const rows: Order[] = [1];", True),
        ("directive.js", "'use strict'; // 1", True),
        ("external.js", "import { sum } from './sum'; export default {sum, n: 1};", True),
        ("orders.test.ts", "export const orders = [1];", True),
        ("index.js", "export * from './sum'; // 1", True),
        ("test.js", "module.exports = [1];", True),
        ("index.js", "import './sum'; // 1", True),
        ("check.js", "require('./sum'); // 1", True),
        ("suite.js", "module.exports = {case: () => 1};", True),
        ("load.js", "export default function () { return 1; }", True),
        ("shape.ts", "export type Size = 1;", True),
        ("init.js", "export const result = run(1);", True),
    ],
)
def test_only_values_in_a_test_folder(tmp_path: Path, path: str, body: str, keep: bool) -> None:
    path = "tests/data/" + path
    _, report = _changed(tmp_path, {path: body}, path, ("1", "2"))
    assert report["tests"] == ([path] if keep else [])


@pytest.mark.parametrize("path", ["src/test_orders.js", "tests/test_orders.ts"])
def test_a_test_name_takes_precedence_over_data(tmp_path: Path, path: str) -> None:
    _, report = _changed(tmp_path, {path: "export const orders = [1];"}, path, ("1", "2"))
    assert report["tests"] == [path]
