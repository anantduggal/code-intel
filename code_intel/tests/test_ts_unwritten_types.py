"""A value whose type nobody wrote: what may take its place on the way counts, too."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

TWO = """class A { a = 1; run() {} }
class B { b = 1; run() {} }
async function load() { return new A() }
"""
SURE, BOTH = {"A": True}, {"A": False, "B": False}


def _run(tmp_path: Path, code: str, ending: str) -> dict[str, bool]:
    links = build_graph(tmp_path, {f"a.{ending}": TWO + code}).iter_edges()
    calls = [e for e in links if e.type == EdgeType.CALLS and ".run:" in e.target_id]
    return {e.target_id.split(":")[1].split(".")[0]: e.confidence >= 0.7 for e in calls}


@pytest.mark.parametrize(
    ("code", "found"),
    [
        ("async function f() { (await load().catch(() => new B())).run() }", BOTH),
        ("async function f() { (await load().then((a) => a, () => new B())).run() }", BOTH),
        ("async function f() { (await load().catch(() => new A())).run() }", SURE),
        ("async function f() { (await load().catch(() => { throw 1 })).run() }", SURE),
        ("async function f() { (await load().catch((e) => { console.log(e) })).run() }", SURE),  # nothing has no ``run``
        ("async function f() { (await load().then((a) => a)).run() }", SURE),
        ("async function f() { (await load().finally(() => new B())).run() }", SURE),
        ("async function f(other: any) { (await load().catch(other)).run() }", {"A": False}),
    ],
)
def test_what_a_failed_promise_gives_instead(tmp_path: Path, code: str, found: dict[str, bool]) -> None:
    assert _run(tmp_path, code, "ts") == found


@pytest.mark.parametrize(
    ("code", "found"),
    [
        ("function f() { const l = [new A()]; l.concat([new B()])[0].run() }", BOTH),
        ("function f() { const l = [new A()]; l.concat(new B())[0].run() }", BOTH),
        ("function f(more) { const l = [new A()]; l.concat(more)[0].run() }", {"A": False}),
        ("function f() { const m = [[new B()]]; const l = [new A()]; l.concat(...m)[0].run() }", BOTH),  # each of them is opened, too
        ("function f(m) { const l = [new A()]; l.concat(...m)[0].run() }", {"A": False}),
        ("function f() { const m = [new B()]; const l = [new A()]; l.toSpliced(0, 0, ...m)[0].run() }", BOTH),
        ("function f() { const l = [new A()]; l.concat([new A()])[0].run() }", SURE),
        ("function f() { const l = [new A()]; l.toSpliced(0, 0, new B())[0].run() }", BOTH),
        ("function f() { const l = [new A()]; l.toSpliced(0, 1)[0].run() }", SURE),
        ("function f() { const l = [new A()]; l.with(0, new B())[0].run() }", BOTH),
        ("function f() { const l = [new A()]; l.slice(1)[0].run() }", SURE),
    ],
)
def test_what_a_list_in_javascript_gets_on_the_way(tmp_path: Path, code: str, found: dict[str, bool]) -> None:
    assert _run(tmp_path, code, "js") == found


@pytest.mark.parametrize("ending", ["js", "ts"])
@pytest.mark.parametrize(
    ("code", "found"),
    [
        ("let open = () => new A()\nfunction change() { open = () => new B() }\nfunction f() { open().run() }", BOTH),
        ("let open = () => new A()\nfunction change() { open = () => new A() }\nfunction f() { open().run() }", SURE),
        ("const other = () => new B()\nlet open = () => new A()\nfunction change() { open = other }\nfunction f() { open().run() }", BOTH),
        ("let open = () => new A()\nfunction change(given) { open = given }\nfunction f() { open().run() }", {"A": False}),
        ("let open\nfunction change() { open = () => new B() }\nfunction f() { open().run() }", {"B": True}),
        ("let open = () => new A()\nfunction f() { open().run() }", SURE),
        (
            "function f() { let open = () => new A(); function change() { open = () => new B() } change(); open().run() }",
            {},
        ),  # not found yet, and not guessed
    ],
)
def test_a_function_that_is_set_again(tmp_path: Path, code: str, found: dict[str, bool], ending: str) -> None:
    assert _run(tmp_path, code, ending) == found


@pytest.mark.parametrize(
    ("code", "found"),
    [
        ("let v: X | Y | null = pick(n); if (v) v.run()", SURE),  # an X, or one of the two that are written
        ("let v: X | Y | null = null; v = pick(n); if (v) { v = { ...v } as X | Y; v.run() }", SURE),
        ("let v: X | B = pick(n); v.run()", BOTH),
        ("let v = pick(n); v.run()", {"A": False}),  # nobody wrote what else it can be
    ],
)
def test_a_value_fits_the_type_that_is_written_for_it(tmp_path: Path, code: str, found: dict[str, bool]) -> None:
    kinds = "class X extends A { x = 1 }\nclass Y extends A { y = 1 }\nfunction pick(n: any) { if (n) return new X(); return n.other }\n"
    assert _run(tmp_path, f"{kinds}function f(n: any) {{ {code} }}", "ts") == found
    if "null = null" not in code:  # the same for a variable of the file
        assert _run(tmp_path, f"{kinds}declare const n: any\n{code}", "ts") == found
