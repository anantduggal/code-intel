"""The store keeps one link for each caller and callee, with the places of all their calls. A review asks of one call on one line, and says the
same from a graph in that form as from the one that it builds itself."""

from __future__ import annotations

import copy
import json
from dataclasses import replace

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import each_call, one_for_each_pair
from code_intel.models import Edge
from code_intel.review.built import as_reviewed
from code_intel.review.engine import review_snapshots
from code_intel.review.linemap import git_diff
from code_intel.review.snapshot import Snapshot, SnapshotBuilder

#: The file that changes, before and after, and one whose function calls it twice.
TWO_CALLS = {
    "Python": (
        "price.py",
        "def price(item):\n    return item\n",
        "def price(item, rate):\n    return item * rate\n",
        {
            "cart.py": "from price import price\n\n\ndef total(a, b):\n    first = price(a)\n    second = price(b)\n    return first + second\n"
        },
    ),
    "TypeScript": (
        "price.ts",
        "export function price(item: number): number {\n  return item\n}\n",
        "export function price(item: number, rate: number): number {\n  return item * rate\n}\n",
        {
            "cart.ts": "import { price } from './price'\n\nexport function total(a: number, b: number): number {\n  const first = price(a)\n  const second = price(b)\n  return first + second\n}\n"
        },
    ),
    "a component": (
        "Price.tsx",
        "export function Price(props: { item: number }) {\n  return <b>{props.item}</b>\n}\n",
        "export function Price(props: { item: number }) {\n  return <i>{props.item}</i>\n}\n",
        {
            "Cart.tsx": "import { Price } from './Price'\n\nexport function Cart(props: { first: number; second: number }) {\n  return (\n    <p>\n      <Price item={props.first} />\n      <Price item={props.second} />\n    </p>\n  )\n}\n"
        },
    ),
    "a hook": (
        "useRate.ts",
        "export function useRate(item: number) {\n  return item\n}\n",
        "export function useRate(item: number) {\n  return item * 2\n}\n",
        {
            "Cart.tsx": "import { useRate } from './useRate'\n\nexport function Cart() {\n  const first = useRate(1)\n  const second = useRate(2)\n  return <b>{first + second}</b>\n}\n"
        },
    ),
    "a chain in Python": (
        "query.py",
        "class Query:\n    def by(self, key):\n        return self\n",
        "class Query:\n    def by(self, key, way):\n        return self\n",
        {
            "cart.py": "from query import Query\n\n\ndef total(q: Query):\n    return (\n        q\n        .by('first')\n        .by('second')\n    )\n"
        },
    ),
    "a chain in TypeScript": (
        "query.ts",
        "export class Query {\n  by(key: string): Query {\n    return this\n  }\n  all() {\n    return 1\n  }\n}\n",
        "export class Query {\n  by(key: string, way: number): Query {\n    return this\n  }\n  all() {\n    return 1\n  }\n}\n",
        {
            "cart.ts": "import { Query } from './query'\n\nexport function total(q: Query) {\n  return q\n    .by('first')\n    .by('second')\n}\n"
        },
    ),
    "a chain in Go": (
        "query.go",
        "package shop\n\ntype Query struct{}\n\nfunc (q Query) By(key string) Query { return q }\n",
        "package shop\n\ntype Query struct{}\n\nfunc (q Query) By(key string, way int) Query { return q }\n",
        {
            "go.mod": "module shop\n\ngo 1.22\n",
            "cart.go": 'package shop\n\nfunc Total(q Query) Query {\n\treturn q.\n\t\tBy("first").\n\t\tBy("second")\n}\n',
        },
    ),
    "once by another name": (
        "cost.py",
        "def cost(item):\n    return item\n",
        "def cost(item, rate):\n    return item * rate\n",
        {
            "cart.py": "from cost import cost\n\n\ndef total(a, b):\n    f = cost\n    first = f(a)\n    second = cost(b)\n    return first + second\n"
        },
    ),
    "once through the type": (
        "price.go",
        "package shop\n\ntype F struct{}\n\nfunc (f F) Of(item int) int { return item }\n",
        "package shop\n\ntype F struct{}\n\nfunc (f F) Of(item int, rate int) int { return item * rate }\n",
        {
            "go.mod": "module shop\n\ngo 1.22\n",
            "cart.go": "package shop\n\nfunc Total(f F) int {\n\tfirst := F.Of(f, 4, 5)\n\tsecond := f.Of(1, 2)\n\treturn first + second\n}\n",
        },
    ),
    "Go": (
        "price.go",
        "package shop\n\nfunc Price(item int) int {\n\treturn item\n}\n",
        "package shop\n\nfunc Price(item int, rate int) int {\n\treturn item * rate\n}\n",
        {
            "go.mod": "module shop\n\ngo 1.22\n",
            "cart.go": "package shop\n\nfunc Total(a, b int) int {\n\tfirst := Price(a)\n\tsecond := Price(b)\n\treturn first + second\n}\n",
        },
    ),
    "Rust": (
        "src/price.rs",
        "pub fn price(item: i64) -> i64 {\n    item\n}\n",
        "pub fn price(item: i64, rate: i64) -> i64 {\n    item * rate\n}\n",
        {
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": "pub mod cart;\npub mod price;\n",
            "src/cart.rs": "use crate::price::price;\n\npub fn total(a: i64, b: i64) -> i64 {\n    let first = price(a);\n    let second = price(b);\n    first + second\n}\n",
        },
    ),
}


def _stored(side: Snapshot) -> Snapshot:
    graph = copy.copy(side.graph)
    graph.normalize_for_storage()
    as_reviewed(graph)
    return replace(side, graph=graph)


@pytest.mark.parametrize("case", TWO_CALLS)
def test_a_review_says_the_same_from_a_stored_graph(git_repo, case: str) -> None:
    path, before, after, others = TWO_CALLS[case]
    repo = git_repo("shop")
    for name, text in {path: before, **others}.items():
        repo.write(name, text)
    repo.commit("a shop")
    repo.write(path, after)
    repo.commit("a rate")

    def said(base: Snapshot, head: Snapshot) -> str:
        report = review_snapshots(base, head, git_diff(repo.path, base.sha, head.sha)).to_dict()
        del report["stats"]  # seconds
        return json.dumps(report, indent=1, sort_keys=True, default=str)

    with SnapshotBuilder(repo.path) as builder:
        sides = [builder.at("HEAD~1"), builder.at("HEAD")]
        own = said(*sides)
        assert '"kind": "caller"' in own, own
        stored = [*map(_stored, sides)]
        links, *_ = one_for_each_pair(sides[0].graph.iter_edges(), sides[0].graph.node_ids())
        assert any("calls" in (link.metadata or {}) for link in links.values()), "two calls, one link"
        assert [[*side.graph.iter_edges()] for side in stored] == [[*side.graph.iter_edges()] for side in sides]
        assert said(*stored) == own


def test_each_call_comes_back_as_it_was() -> None:
    ids = {"a.py:f:Function", "b.py:g:Function"}

    def call(line: int, confidence: float, **more: object) -> Edge:
        return Edge("a.py:f:Function", "b.py:g:Function", EdgeType.CALLS, confidence, {"call_line": line, **more})

    calls = [
        call(9, 0.5, via_alias="h", lacks="Old"),
        call(3, 1.0, call_at=[4, 4]),
        call(5, 1.0, through_type="G", dispatch_from="G", lacks="Bare"),
    ]
    [link] = one_for_each_pair(calls, ids)[0].values()
    assert link.metadata["lacks"] == "Bare, Old"  # said of the link, and of each call that has it
    in_text = [calls[1], calls[2], calls[0]]
    assert each_call(link) == in_text
    # an update joins what it stored with what it finds again
    late = call(12, 0.6, derived=True)
    [again] = one_for_each_pair([link, late], ids)[0].values()
    assert each_call(again) == [*in_text, late]
    assert each_call(calls[0]) == [calls[0]]
