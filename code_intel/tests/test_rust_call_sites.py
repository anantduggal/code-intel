"""Locations of Rust calls before storage combines repeated edges."""

import pytest

from code_intel.constants import EdgeType
from code_intel.review.snapshot import build_graph
from code_intel.tests.graph_fixture import write_repo

SOURCE = """\
pub struct Goods;
pub struct Shipping;
impl Goods {
    fn price(&self, n: i32) -> i32 { n }
    fn keep(&self, _: i32) -> &Self { self }
}
impl Shipping { fn price(&self, n: i32, m: i32) -> i32 { n + m } }
pub fn total(goods: Goods, shipping: Shipping) -> i32 {
    let _ = "café"; goods.price(2) + shipping.price(2, 3) + goods.price(4)
}
pub fn chain(goods: Goods) {
    goods
        .keep(1)
        .keep(2).keep(3);
}
pub mod shop { pub fn at<T>(_: T) -> i32 { 4 } }
pub fn nested(goods: Goods) {
    let _ = "é"; assert_eq!(shop::at::<u8>(0), goods.price(4));
    assert_eq!(shop::at(0),
        goods.price(4));
    assert!(matches!(goods.price(4), 4));
}
"""


@pytest.fixture(scope="module")
def sites(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[tuple[int, list[int]]]]:
    pytest.importorskip("tree_sitter_rust")
    root = write_repo(
        tmp_path_factory.mktemp("shop"),
        {
            "Cargo.toml": '[package]\nname = "sites"\nversion = "0.1.0"\nedition = "2021"\n',
            "src/lib.rs": SOURCE,
        },
    )
    graph = build_graph(root, None)
    result: dict[str, list[tuple[int, list[int]]]] = {}
    for edge in graph.get_edges(EdgeType.CALLS):
        key = edge.source_id.split(":")[1] + " " + edge.target_id.split(":")[1]
        result.setdefault(key, []).append((edge.metadata["call_line"], edge.metadata["call_at"]))
    graph.normalize_for_storage()
    kept = graph.get_edges(EdgeType.CALLS, "src/lib.rs:chain:Function")
    assert len(kept) == 1
    assert (kept[0].metadata["call_line"], kept[0].metadata["call_at"]) in result["chain Goods.keep"]
    return result


def test_same_name_and_repeated_target(sites) -> None:
    line = SOURCE.splitlines()[8]
    assert sorted(sites["total Goods.price"]) == [(9, [9, line.index("price")]), (9, [9, line.rindex("price")])]
    assert sites["total Shipping.price"] == [(9, [9, line.index("price(2, 3)")])]


def test_chain_on_several_lines(sites) -> None:
    assert sorted(sites["chain Goods.keep"]) == [(13, [13, 9]), (14, [14, 9]), (14, [14, 17])]


def test_qualified_calls_and_reparsed_macro_arguments(sites) -> None:
    lines = SOURCE.splitlines()
    assert sorted(sites["nested shop.at"]) == [(n, [n, lines[n - 1].index("at")]) for n in (18, 19)]
    assert sorted(sites["nested Goods.price"]) == [(n, [n, lines[n - 1].index("price")]) for n in (18, 20, 21)]
