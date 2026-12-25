"""Every link of a TypeScript call stands where the name of that call is written, and each call has a link of its own."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph, places_of
from code_intel.review.snapshot import build_graph
from code_intel.tests.graph_fixture import write_repo
from pipeline.languages.ts_calls import TsCallTracer

KINDS = """export class Goods {
  price(x: number): Goods { return this }
}
export class Shipping { price(x: number, y: number) { return x + y } }
export function tax(x: number) { return x }
export function Row(props: { goods: Goods }) { return <b /> }
export const levy = tax
"""
HEAD = 'import { Goods, Row, Shipping, levy, tax } from "./kinds"\nimport * as kinds from "./kinds"\n'


def _places(graph: KnowledgeGraph, text: str) -> list[tuple[str, str]]:
    """(name of the target, the source text from the place on) for each place where ``f`` uses the other file."""
    lines, found = text.split("\n"), set()
    for edge in (e for e in graph.iter_edges() if e.type != EdgeType.USES_TYPE):
        if edge.source_id.startswith("use.tsx:f:") and edge.target_id.startswith("kinds.tsx:"):
            assert edge.metadata and "call_at" in edge.metadata
            found |= {(edge.target_id.split(":")[1], lines[line - 1][column:]) for line, column in places_of(edge.metadata)}
    return sorted(found)


@pytest.mark.parametrize(
    ("body", "places"),
    [
        (
            "goods.price(2); shipping.price(2, 3)",
            [("Goods.price", "price(2); shipping.price(2, 3) }"), ("Shipping.price", "price(2, 3) }")],
        ),
        ("return tax(1) + tax(2)", [("tax", "tax(1) + tax(2) }"), ("tax", "tax(2) }")]),
        ("return ['déjà 🛒', tax(1)]", [("tax", "tax(1)] }")]),  # characters, not bytes
        ("return goods\n  .price(1)\n  .price(2)", [("Goods.price", "price(1)"), ("Goods.price", "price(2) }")]),
        ("return kinds.tax(1)", [("tax", "tax(1) }")]),
        ("return goods!.price(1)", [("Goods.price", "price(1) }")]),
        ("return goods.price.call(goods, 1)", [("Goods.price", "price.call(goods, 1) }")]),
        ("return new Goods()", [("Goods", "Goods() }")]),
        ("return new kinds.Goods()", [("Goods", "Goods() }")]),
        ("return <Row goods={goods} />", [("Row", "Row goods={goods} /> }")]),
        ("return levy(1)", [("levy", "levy(1) }"), ("tax", "levy(1) }")]),  # the name that is written there
        ("Row({ goods }); return <Row goods={goods} />", [("Row", "Row goods={goods} /> }"), ("Row", "Row({ goods }); return <Row goods={goods} /> }")]),
        ("(either ? goods : shipping).price(1, 2)", [("Goods.price", "price(1, 2) }"), ("Shipping.price", "price(1, 2) }")]),
        ("goods.price(1); (either ? goods : shipping).price(1, 2)", [
            ("Goods.price", "price(1); (either ? goods : shipping).price(1, 2) }"),
            ("Goods.price", "price(1, 2) }"),
            ("Shipping.price", "price(1, 2) }"),
        ]),
        ("let one = goods as any; one = goods; if (either) { one = shipping }\none.price(1, 2)", [  # what the variable holds there
            ("Goods.price", "price(1, 2) }"), ("Shipping.price", "price(1, 2) }"),
        ]),
    ],
)  # fmt: skip
def test_a_link_stands_where_the_name_of_its_call_is_written(tmp_path: Path, body: str, places: list[tuple[str, str]]) -> None:
    text = f"{HEAD}export function f(goods: Goods, shipping: Shipping, either: boolean) {{\n{body} }}\n"
    repo = write_repo(tmp_path / "repo", {"kinds.tsx": KINDS, "use.tsx": text})
    assert _places(build_graph(repo, None), text) == places


def test_each_use_that_is_no_call_has_its_place(tmp_path: Path) -> None:
    files = {
        "lib.ts": "export const LIMIT = 3\nexport const price = (n: number) => n\nexport const show = price\n",
        "use.ts": """import { LIMIT, show } from "./lib"
export function f() {
  show(LIMIT)
  show(2)
  return LIMIT + LIMIT
}
""",
    }
    graph = build_graph(write_repo(tmp_path / "repo", files), None)
    graph.normalize_for_storage()
    places = {
        (e.type.value, e.target_id.split(":")[1]): places_of(e.metadata) for e in graph.iter_edges() if e.source_id == "use.ts:f:Function"
    }
    assert places == {
        ("REFERENCES", "LIMIT"): [[3, 7], [5, 9], [5, 17]],
        ("REFERENCES", "show"): [[3, 2], [4, 2]],
        ("CALLS", "price"): [[3, 2], [4, 2]],
    }


def test_a_use_beside_a_call_is_known_and_the_call_is_not_told_twice(tmp_path: Path) -> None:
    files = {
        "make.ts": "export const make = () => () => 1\n",
        "lib.ts": 'import { make } from "./make"\nexport const run = make()\nexport const Style = make()\nexport const { half } = make()\n',
        "use.tsx": """import * as lib from "./lib"
import { run, Style, half } from "./lib"
import { make } from "./make"
export function App(p: any) {
  p.show(run, lib.run)
  run()
  lib.run()
  const kept = [make(), half]
  return <Style other={Style}>{kept}</Style>
}
""",
    }
    graph = build_graph(write_repo(tmp_path / "repo", files), None)
    graph.normalize_for_storage()
    uses = {
        (e.type.value, e.target_id.split(":")[1]): places_of(e.metadata)
        for e in graph.iter_edges()
        if e.source_id.startswith("use.tsx:App:") and e.type.value != "MEMBER_OF"
    }
    assert uses == {
        ("CALLS", "run"): [[6, 2], [7, 6]],
        ("REFERENCES", "run"): [[5, 9], [5, 18]],
        ("RENDERS", "Style"): [[9, 10]],
        ("REFERENCES", "Style"): [[9, 23]],
        ("CALLS", "make"): [[8, 16]],  # and not where ``half`` stands, which is made with it
    }


def test_a_constant_says_where_its_value_uses_another_symbol(tmp_path: Path) -> None:
    files = {
        "make.ts": "export const make = (n: number) => ({ n, half: n })\n",
        "kit.ts": 'import { make } from "./make"\nexport const { half } = make(4)\nexport const ROOT = 2\n',
        "use.ts": """import { half, ROOT } from "./kit"
import { make } from "./make"
export const wide = {
  a: ROOT,
  b: [ROOT, make(ROOT)],
  c: half + half,
}
export const again = make(1).n + make(2).n
""",
    }
    graph = build_graph(write_repo(tmp_path / "repo", files), None)
    graph.normalize_for_storage()
    uses = [e for e in graph.iter_edges() if e.source_id.endswith(":Constant")]
    assert {(e.source_id.split(":")[1], e.target_id.split(":")[1]): places_of(e.metadata) for e in uses} == {
        ("wide", "ROOT"): [[4, 5], [5, 6], [5, 17]],
        ("wide", "make"): [[5, 12], [6, 5], [6, 12]],  # ``half`` is no symbol: what it is made with, where it is used
        ("again", "make"): [[8, 21], [8, 33]],
    }


def test_what_stands_behind_a_name_is_read_once_however_often_it_is_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    walks: list[tuple[str, str]] = []
    real = TsCallTracer._made_with
    monkeypatch.setattr(TsCallTracer, "_made_with", lambda self, key, *more: walks.append(key) or real(self, key, *more))
    files = {
        "make.ts": "export const make = (n: number) => ({ n, half: n })\n",
        "use.ts": 'import { make } from "./make"\nexport const { half } = make(4)\nexport const sum = ' + " + ".join(["half"] * 40) + "\n",
    }
    graph = build_graph(write_repo(tmp_path / "repo", files), None)
    [link] = [e for e in graph.iter_edges() if e.source_id == "use.ts:sum:Constant"]  # one from the start, not 40 to be joined
    assert len(places_of(link.metadata)) == 40
    assert walks.count(("frontend/use.ts", "half")) == 1
