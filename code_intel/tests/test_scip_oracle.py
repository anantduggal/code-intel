"""eval/scip_oracle.py scores a graph against a SCIP index."""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_scip_overlay import _encode
from eval import scip_oracle as so

pytestmark = pytest.mark.measuring

CART = 'pub struct Cart {}\n\nimpl Cart {\n    pub fn add(&mut self) {}\n}\n\n#[cfg(feature = "more")]\npub fn spare() {}\n'
ORDERS = "use shop_cart::{Cart};\n\npub fn place(c: &mut Cart) {\n    c.add();\n    shop_cart::spare();\n}\n"


def _at(source: str, line: int, word: str, symbol: str, enclosing: tuple[int, int, int, int] | None = None) -> so.Occurrence:
    col = source.splitlines()[line].index(word)
    return so.Occurrence(line, col, line, col + len(word), symbol, so.DEFINITION if enclosing else 0, enclosing)


def test_the_command_scores_a_graph_by_an_index(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pytest.importorskip("tree_sitter_rust")
    build_graph(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n',
            "crates/cart/Cargo.toml": '[package]\nname = "shop-cart"\nversion = "0.1.0"\n',
            "crates/cart/src/lib.rs": CART,
            "crates/orders/Cargo.toml": '[package]\nname = "shop-orders"\nversion = "0.1.0"\n[dependencies]\nshop-cart = { path = "../cart" }\n',
            "crates/orders/src/lib.rs": ORDERS,
        },
    )
    cargo = "rust-analyzer cargo shop-"
    place, add, cart = cargo + "orders 0.1.0 place().", cargo + "cart 0.1.0 impl#[Cart]add().", cargo + "cart 0.1.0 Cart#"
    index = so.ScipIndex(
        "rust-analyzer",
        "1.2",
        documents=[
            so.Document(
                "crates/orders/src/lib.rs",
                "rust",
                [_at(ORDERS, 2, "place", place, (2, 0, 5, 1)), _at(ORDERS, 3, "add", add), _at(ORDERS, 0, "Cart", cart)],
                symbols=[so.SymbolInfo(place, 17, "place")],
            ),
            so.Document(
                "crates/cart/src/lib.rs",
                "rust",
                [
                    _at(CART, 3, "add", add, (3, 4, 3, 28)),
                    _at(CART, 0, "Cart", cart, (0, 0, 0, 18)),
                    _at(CART, 2, "Cart", cargo + "cart 0.1.0 Basket#", (2, 0, 4, 1)),
                ],
            ),
        ],
    )
    truth = so.build_truth(index, tmp_path / "repo")
    assert truth.calls == {(place, add)}
    assert (truth.definitions[place].kind, truth.definitions[add].kind) == (17, 0)
    assert truth.imports == {("crates/orders/src/lib.rs", "crates/cart/src/lib.rs")}
    (tmp_path / "index.scip").write_bytes(_encode(index))
    capsys.readouterr()
    assert so.main(["--index", str(tmp_path / "index.scip"), "--repo", str(tmp_path / "repo"), "--graph", str(tmp_path / "out")]) == 0
    said = json.loads(capsys.readouterr().out)
    assert {k: (said[k]["hits"], said[k]["expected"], said[k]["produced"]) for k in ("definitions", "calls", "imports")} == {
        "definitions": (3, 4, 4),
        "calls": (1, 1, 1),
        "imports": (1, 1, 1),
    }  # the index does not list spare, which is not in every build, and the graph has no Basket
    assert (said["missed_definitions"], said["calls_produced_with_unmatched_endpoint"]) == ({"type": 1}, 1)
    assert said["definitions_excluding_cfg_gated_extras"]["cfg_gated_extras"] == 1


def test_scip_implementations_from_impl_symbols() -> None:
    """rust-analyzer's impl symbols name both sides (`impl#[Cart][Priced]price().`): the oracle pairs them with the
    workspace trait's declaration, never with a struct that shares the trait's name, and skips std traits."""
    pkg = "rust-analyzer cargo shop 0.1.0 "
    kinds = {
        "Priced#": 53,
        "Priced#price().": 6,
        "Cart#": 49,
        "Debug#": 49,
        "impl#[Cart][Priced]price().": 6,
        "impl#[Cart][`std::fmt::Debug`]fmt().": 6,
        "impl#[Cart][Debug]fmt().": 6,
    }
    defs = {
        pkg + "lib/" + tail: so.Definition(pkg + "lib/" + tail, "src/lib.rs", 0, "type", kind, tail, None) for tail, kind in kinds.items()
    }
    got = {(a.rsplit("/", 1)[-1], b.rsplit("/", 1)[-1]) for a, b in so._rust_implementations(defs, Counter())}
    assert got == {("impl#[Cart][Priced]price().", "Priced#price()."), ("Cart#", "Priced#")}


def test_scip_profile_call_after(tmp_path: Path) -> None:
    """A profile's call_after decides what must follow a reference for it to count as a call: Java's
    ``new Box<>(1)`` is one only with a pattern that allows the diamond before ``(``."""
    lines = ["class A {", "  void f() { g(); new Box<>(1); }", "  void g() {}", "}", "class Box { Box(int x) {} }"]
    (tmp_path / "A.java").write_text("\n".join(lines) + "\n")
    f, g, ctor = "semanticdb maven . . A#f().", "semanticdb maven . . A#g().", "semanticdb maven . . Box#`<init>`()."

    def occ(line: int, word: str, symbol: str, *, after: int = 0, role: int = 0, enclosing=None) -> so.Occurrence:
        col = lines[line].index(word, after)
        return so.Occurrence(line, col, line, col + len(word), symbol, role, enclosing)

    doc = so.Document(
        path="A.java",
        language="java",
        occurrences=[
            occ(1, "f", f, role=so.DEFINITION, enclosing=(1, 2, 1, len(lines[1]))),
            occ(2, "g", g, role=so.DEFINITION, enclosing=(2, 2, 2, len(lines[2]))),
            occ(4, "Box", ctor, after=6, role=so.DEFINITION, enclosing=(4, 12, 4, len(lines[4]) - 2)),
            occ(1, "g", g, after=10),
            occ(1, "Box", ctor),
        ],
    )
    index = so.ScipIndex(documents=[doc])
    base = so.PROFILES["java"]

    def callees(profile: so.LanguageProfile) -> set[tuple[str, str]]:
        so.register_profile("java", profile)
        return {(caller, callee) for _p, _l, caller, callee in so.build_truth(index, tmp_path, "java").call_sites}

    try:
        default = callees(base)
        diamond = callees(
            so.LanguageProfile(
                extensions=base.extensions,
                def_filter=base.def_filter,
                rename=base.rename,
                import_line=base.import_line,
                path_separator=base.path_separator,
                call_after=re.compile(r"\s*(?:<[^;{}()]*>\s*)?\("),
            )
        )
    finally:
        so.register_profile("java", base)
    assert default == {(f, g)}
    assert diamond == {(f, g), (f, ctor)}
