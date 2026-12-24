"""The TypeScript checker of the impact oracle: a required parameter is added, and every place that breaks is named."""

import os
import shutil
from pathlib import Path

import pytest

from eval.oracle.checkers.tsc import TscChecker, add_required_parameter
from eval.oracle.core import SENTINEL_PREFIX, Symbol

pytestmark = pytest.mark.measuring

TYPESCRIPT = os.environ.get("TS_ORACLE_TYPESCRIPT")
NEW = "oracle_req_0: { oracle_req_0: never }"


def _symbol(source: str, name: str, kind: str = "Function", path: str = "a.ts") -> Symbol:
    line = next(i for i, text in enumerate(source.splitlines(), 1) if f"{name}" in text)
    return Symbol(f"{path}:{name}", name, kind, path, line, line)


@pytest.mark.parametrize(
    ("source", "name", "expected"),
    [
        ("function f() {}", "f", f"function f({NEW}) {{}}"),
        ("function f(a: number) {}", "f", f"function f(a: number, {NEW}) {{}}"),
        ("function f(a: number, b?: string) {}", "f", f"function f(a: number, {NEW}, b?: string) {{}}"),
        ("function f(a = 1) {}", "f", f"function f({NEW}, a = 1) {{}}"),
        ("function f(a: number, ...r: string[]) {}", "f", f"function f(a: number, {NEW}, ...r: string[]) {{}}"),
        ("const f = x => x", "f", f"const f = (x, {NEW}) => x"),
        ("class K { m = (a: number) => a }", "K.m", f"class K {{ m = (a: number, {NEW}) => a }}"),
        ("interface I { m(a: number): void }", "I.m", f"interface I {{ m(a: number, {NEW}): void }}"),
        (
            "export function f(a: 1): void\nexport function f(a: any) {}",
            "f",
            f"export function f(a: 1, {NEW}): void\nexport function f(a: any, {NEW}) {{}}",
        ),
    ],
)
def test_the_parameter_goes_where_every_call_must_give_it(source: str, name: str, expected: str) -> None:
    assert add_required_parameter(source, _symbol(source, name.split(".")[-1]), "oracle_req_0") == expected


def test_a_function_behind_a_declared_type_is_no_target() -> None:
    source = "const f: Handler = (a) => a"
    assert add_required_parameter(source, _symbol(source, "f"), "oracle_req_0") is None


def test_the_target_is_found_by_its_name_not_only_its_line() -> None:
    source = "class First { read() {} } class Second { read() {} }"
    second = Symbol("a.ts:Second.read:Method", "read", "Method", "a.ts", 1, 1)
    assert add_required_parameter(source, second, "oracle_req_0") == f"class First {{ read() {{}} }} class Second {{ read({NEW}) {{}} }}"


def test_javascript_is_left_alone() -> None:
    assert add_required_parameter("function f() {}", _symbol("function f() {}", "f", path="a.js"), "oracle_req_0") is None


@pytest.mark.skipif(not TYPESCRIPT or shutil.which("node") is None, reason="needs node and TS_ORACLE_TYPESCRIPT")
def test_calls_callbacks_and_implementations_that_break_are_named(tmp_path: Path) -> None:
    a = "export function f(a: number, b?: string) { return a }\nexport class K { m(a: number) { return a } }\nexport interface I { m(a: number): number }\n"
    b = """import { f, I, K } from "./a"
f(1)
f(1, "x")
export const viaCallback = [1].map(f)
new K().m(1)
export const i: I = new K()
export const fine = String(1)
"""
    checker = TscChecker()
    f = checker.mutate(a, _symbol(a, "f"), f"{SENTINEL_PREFIX}0")
    both = checker.mutate(f or "", Symbol("a.ts:K.m", "m", "Method", "a.ts", 2, 2), f"{SENTINEL_PREFIX}1")
    (tmp_path / "a.ts").write_text(both or "")
    (tmp_path / "b.ts").write_text(b)
    (tmp_path / "tsconfig.json").write_text(
        '{"compilerOptions": {"strict": true, "target": "esnext", "types": [], "noUnusedParameters": true}}'
    )
    assert {(d.file, d.line, d.sentinel) for d in checker.check(tmp_path)} == {
        ("b.ts", 2, 0),
        ("b.ts", 3, 0),
        ("b.ts", 4, 0),
        ("b.ts", 5, 1),
        ("b.ts", 6, 1),
    }
