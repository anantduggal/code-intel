"""The items of a list are those that are written in it and those that are put into it later."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

CLASSES = """class Shop { save() {} }
class Order { save() {} }
function shops() { return [new Shop()] }
const kept = [new Shop()]
const more = []
more.push(new Order())
"""
SHOP, ORDER = {"Shop.save": True}, {"Order.save": True}
BOTH = {"Shop.save": False, "Order.save": False}  # either may run


def saves(folder: Path, files: dict[str, str], caller: str | None) -> dict[str, bool]:
    """Each ``save`` that a function calls, with whether that is certain; of any function where none is named."""
    return {
        e.target_id.split(":")[1]: e.confidence >= 0.8
        for e in build_graph(folder, files).iter_edges()
        if e.type == EdgeType.CALLS and e.target_id.endswith(".save:Method") and caller in (None, e.source_id.split(":")[1].split(".")[-1])
    }


@pytest.mark.parametrize("name", ["a.ts", "a.js"])
@pytest.mark.parametrize(
    ("code", "called"),
    [
        ("const l = [new Shop()]; l.forEach((s) => s.save())", SHOP),
        ("const l = []; l.push(new Shop()); for (const s of l) s.save()", SHOP),
        ("const l = [new Shop()]; l.push(new Order()); l.map((s) => s.save())", BOTH),
        ("const l = [new Shop()]; l.push(new Shop(), new Shop()); l[0].save()", SHOP),
        ("const l = [new Shop()]; l.unshift(new Order()); l.pop().save()", BOTH),
        ("const l = [new Shop()]; l.splice(0, 1, new Order()); l.at(0).save()", BOTH),
        ("const l = new Array(3); const k = []; k[0] = new Order(); k[0].save()", ORDER),
        ("const l = []; l.push(...shops()); l[0].save()", SHOP),
        ("const l = [new Shop()]; [1].forEach(() => { l.push(new Order()) }); l[0].save()", BOTH),
        ("const l = [new Shop()]; l.push(l.shift()); l[0].save()", SHOP),
        ("const l = shops(); l[0].save()", SHOP),
        ("const l = shops(); l.push(new Order()); l[0].save()", BOTH),
        ("kept.forEach((s) => s.save())", SHOP),
        ("more.forEach((s) => s.save())", ORDER),
        ("const l = [new Shop()]; { const l = []; l.push(new Order()) } l[0].save()", SHOP),
        ("const l = [new Shop()]; l.push(x); l[0].save()", {"Shop.save": False}),
        ("const l = []; l[0].save()", {}),
    ],
)
def test_the_items_of_a_list_in_a_variable(tmp_path: Path, name: str, code: str, called: dict[str, bool]) -> None:
    links = build_graph(tmp_path, {name: f"{CLASSES}export function f(x) {{ {code} }}\n"}).iter_edges()
    found = {
        e.target_id.split(":")[1]: e.confidence >= 0.8 for e in links if e.type == EdgeType.CALLS and e.target_id.endswith(".save:Method")
    }
    assert found == called


def test_who_gets_a_list_of_javascript_may_put_more_into_it(tmp_path: Path) -> None:
    code = "class Shop { save() {} }\nexport function f(add) { const l = [new Shop()]; add(l); l[0].save() }\n"
    for name, sure in (("a.js", False), ("a.ts", True)):  # TypeScript lets in only what fits a Shop
        links = build_graph(tmp_path / name[2:], {name: code}).iter_edges()
        assert [e.confidence >= 0.8 for e in links if e.target_id.endswith(".save:Method") and e.type == EdgeType.CALLS] == [sure]


@pytest.mark.parametrize(
    "code",  # each puts an Order into the list through something else than its own name; Node runs save of both
    [
        "const other = l; other.push(new Order())",
        "const box = { l }; box.l.push(new Order())",
        "const [other] = [l]; other.push(new Order())",
        "const other = l || []; other.push(new Order())",
        "const other = x ? [] : l; other.push(new Order())",
        "const other = await l; other.push(new Order())",
        "const add = l.push.bind(l); add(new Order())",
        "const give = () => l; give().push(new Order())",
        "function* give() { yield l } for (const other of give()) other.push(new Order())",
        "function fill(other = l) { other.push(new Order()) } fill()",
        "class Box { items = l } new Box().items.push(new Order())",
        "try { throw l } catch (other) { other.push(new Order()) }",
        "function tag(parts, other) { other.push(new Order()) } tag`${l}`",
        "l.reverse().push(new Order())",
        "const sorted = l.sort(); sorted.push(new Order())",
        "l.map((s, i, other) => { if (other.length < 2) other.push(new Order()) })",
        "l.map(function (...all) { if (all[2].length < 2) all[2].push(new Order()) })",
    ],
)
def test_a_list_of_javascript_that_gets_out_may_have_more_in_it(tmp_path: Path, code: str) -> None:
    body = f"export async function f(x) {{ const l = [new Shop()]; {code}; for (const s of l) s.save() }}\n"
    assert saves(tmp_path, {"a.js": CLASSES + body}, "f") == {"Shop.save": False}


@pytest.mark.parametrize(
    "code",
    [
        "if (!l || l.length === 0 || typeof l === 'string') return",
        "const [first] = l, copy = [...l], both = l.concat([new Order()]); copy.push(new Order())",
        "l.forEach((s) => s.save()); l.map(show); `${l}`",
        "l.sort((a, b) => 1).slice(1); l[0]; for (const s of l) s; (l || []).length",
    ],
)
def test_a_list_of_javascript_that_is_only_read_keeps_what_is_in_it(tmp_path: Path, code: str) -> None:
    body = f"function show(s) {{ return 1 }}\nexport function f() {{ const l = [new Shop()]; {code}; for (const s of l) s.save() }}\n"
    assert saves(tmp_path, {"a.js": CLASSES + body}, "f") == SHOP


def test_a_list_of_javascript_that_another_file_or_function_has(tmp_path: Path) -> None:
    exported = CLASSES + "export const l = [new Shop()]\nexport function f() { l.forEach((s) => s.save()) }\n"
    assert saves(tmp_path / "exported", {"a.js": exported}, "f") == {"Shop.save": False}
    by_name = CLASSES + "const l = [new Shop()]\nexport function f() { l.forEach((s) => s.save()) }\nexport { l }\n"
    assert saves(tmp_path / "by_name", {"a.js": by_name}, "f") == {"Shop.save": False}
    one_for_all = CLASSES + "const l = [new Shop()]\nfunction all() { return l }\nexport function f() { l[0].save() }\n"
    assert saves(tmp_path / "one_for_all", {"a.js": one_for_all}, "f") == {"Shop.save": False}
    kept = CLASSES + "let later\nfunction make() { const l = [new Shop()]; later = () => l[0].save(); return l }\n"
    assert saves(tmp_path / "kept", {"a.js": kept}, None) == {"Shop.save": False}
    field = CLASSES + "class Box { constructor() { this.items = shops() } f() { this.items.forEach((s) => s.save()) } }\n"
    assert saves(tmp_path / "field", {"a.js": field}, "f") == {"Shop.save": False}
    inner = CLASSES + "export function f() { const rows = [[new Shop()]]; rows[0].push(new Order()); rows[0].forEach((s) => s.save()) }\n"
    assert saves(tmp_path / "inner", {"a.js": inner}, "f") == {"Shop.save": False}


def test_what_is_put_into_a_list_that_a_function_or_a_loop_gets(tmp_path: Path) -> None:
    code = """
async function load() { return [new Shop()] }
export function given() { load().then((l) => { l.push(new Order()); l.forEach((s) => s.save()) }) }
export function each() { for (const l of [shops()]) { l.push(new Order()); l.forEach((s) => s.save()) } }
export function twice() { { const l = [new Shop()]; l[0].save() } const l = [new Shop()]; l.push(new Order()); l[0].save() }
"""
    assert saves(tmp_path / "given", {"a.js": CLASSES + code}, "given") == BOTH
    assert saves(tmp_path / "each", {"a.js": CLASSES + code}, "each").keys() == BOTH.keys()
    assert saves(tmp_path / "twice", {"a.ts": CLASSES + code}, "twice") == {"Shop.save": True, "Order.save": False}
