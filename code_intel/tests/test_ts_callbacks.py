"""What a promise or a list hands to a callback has its type there, and what the callback gives back has one, too."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_graph

SHOP = """export class Item { sell() {} }
export class Shop { item = new Item(); save() {} }
export async function load() { return new Shop() }
export function all(): Shop[] { return [] }
"""


@pytest.mark.parametrize(
    ("code", "called"),
    [
        ("load().then((s) => s.save())", {"save"}),
        ("load().then(({ item }) => item.sell())", {"sell"}),
        ("load().then(function (s) { s.save() }, (error) => error.save())", {"save"}),
        ("load().catch(() => undefined).finally(() => {}).then((s) => s.save())", {"save"}),
        ("load().then((s) => s.item).then((i) => i.sell())", {"sell"}),
        ("load().then((s) => load()).then((s) => s.save())", {"save"}),  # a promise of a promise is one
        ("const i = await load().then((s) => s.item); i.sell()", {"sell"}),
        ("all().forEach(({ item }) => item.sell())", {"sell"}),
        ("all().map((s) => s.item).forEach((i) => i.sell())", {"sell"}),
        ("for (const i of all().map((s) => s.item)) i.sell()", {"sell"}),
        # nothing is made up
        ("load().catch((error) => error.save())", set()),
        ("load().then(undefined, (error) => error.save())", set()),
        ("load().then((s) => { const load = s.item; return load }).then((i) => i.save())", set()),
        ("load().then((s) => 1).then((n) => n.save())", set()),
        ("all().map((s) => s.item).forEach((i) => i.save())", set()),
    ],
)
def test_the_callback_of_a_promise_or_a_list(tmp_path: Path, code: str, called: set[str]) -> None:
    text = f'import {{ all, load }} from "./shop"\nexport async function run() {{ {code} }}\n'
    links = build_graph(tmp_path, {"shop.ts": SHOP, "use.ts": text}).iter_edges()
    found = {e.target_id.split(":")[1] for e in links if e.type == EdgeType.CALLS and e.source_id.startswith("use.ts")}
    assert {name.split(".")[1] for name in found if "." in name and not name.startswith("run.")} == called


def test_a_constant_that_names_a_function_and_calls_it(tmp_path: Path) -> None:
    """``[price].map((f) => f(1))``: the name in the list is a use of its own, beside the call through ``f`` on the same line."""
    files = {
        "own.ts": "export function price(n: number) { return n }\n",
        "take.ts": "import { price } from './own'\nexport const all = [price].map((f) => f(1))\nexport const one = price(2)\n",
    }
    links = [e for e in build_graph(tmp_path, files).iter_edges() if e.target_id == "own.ts:price:Function" and ":Constant" in e.source_id]
    assert {(e.source_id.split(":")[1], e.type, *(e.metadata or {})["call_at"]) for e in links} == {
        ("all", EdgeType.REFERENCES, 2, 20),
        ("all", EdgeType.CALLS, 2, 38),
        ("one", EdgeType.REFERENCES, 3, 19),  # the file makes this call when it is loaded
    }
