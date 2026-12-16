"""The Java profile of the SCIP oracle (eval/oracle/java_scip.py): which scip-java definitions count as symbols, how
constructors are named, and where calls in field initializers belong. The scorer itself is eval/scip_oracle.py's."""

from __future__ import annotations

import textwrap
from collections import Counter
from pathlib import Path

from eval import scip_oracle as so
from eval.oracle.java_scip import JavaProfile, attribute_field_calls, owner_symbol

PKG = "scip-java maven . . com/example/shop/"
SOURCE = textwrap.dedent("""\
    package com.example.shop;

    public class Cart {
        public static final int LIMIT = 10;
        private int count = Item.start();
        public Cart() { }
        public int total() { return count; }
    }

    interface Rule {
        int WEIGHT = 1;
    }

    enum Size {
        @Deprecated SMALL,
        LARGE;
        private final int code = 0;
    }

    class Plain { }
""")


def _def(symbol: str, line: int, cls: str, name: str) -> so.Definition:
    return so.Definition(symbol, "Cart.java", line, cls, 0, name, None)


def _profile(tmp_path: Path) -> tuple[JavaProfile, dict[str, so.Definition]]:
    (tmp_path / "Cart.java").write_text(SOURCE)
    defs = {d.symbol: d for d in [
        _def(PKG + "Cart#", 2, "type", "Cart"),
        _def(PKG + "Cart#LIMIT.", 3, "term", "LIMIT"),
        _def(PKG + "Cart#count.", 4, "term", "count"),
        _def(PKG + "Cart#`<init>`().", 5, "method", "<init>"),
        _def(PKG + "Cart#total().", 6, "method", "total"),
        _def(PKG + "Rule#", 9, "type", "Rule"),
        _def(PKG + "Rule#WEIGHT.", 10, "term", "WEIGHT"),
        _def(PKG + "Size#", 13, "type", "Size"),
        _def(PKG + "Size#SMALL.", 14, "term", "SMALL"),
        _def(PKG + "Size#LARGE.", 15, "term", "LARGE"),
        _def(PKG + "Size#code.", 16, "term", "code"),
        _def(PKG + "Plain#", 19, "type", "Plain"),
        _def(PKG + "Plain#`<init>`().", 19, "method", "<init>"),  # implicit: at the class name
    ]}
    profile = JavaProfile(tmp_path)
    for d in defs.values():
        d.name = profile.rename(d, defs)
    return profile, defs


def test_owner_symbol() -> None:
    assert owner_symbol(PKG + "Cart#total().") == PKG + "Cart#"
    assert owner_symbol(PKG + "Cart#`<init>`(+1).") == PKG + "Cart#"
    assert owner_symbol(PKG + "Cart#LIMIT.") == PKG + "Cart#"
    assert owner_symbol(PKG + "Cart#Line#") == PKG + "Cart#"


def test_constructors_take_their_type_name(tmp_path: Path) -> None:
    defs = _profile(tmp_path)[1]
    assert defs[PKG + "Cart#`<init>`()."].name == "Cart"
    assert defs[PKG + "Cart#total()."].name == "total"


def test_symbols_are_types_methods_and_constants(tmp_path: Path) -> None:
    profile, defs = _profile(tmp_path)
    kept = {s.removeprefix(PKG) for s, d in defs.items() if profile.def_filter(d)}
    assert kept == {"Cart#", "Cart#LIMIT.", "Cart#`<init>`().", "Cart#total().", "Rule#", "Rule#WEIGHT.",
                    "Size#", "Size#SMALL.", "Size#LARGE.", "Plain#"}
    # left out: an instance field, an enum's field, and Plain's implicit constructor (no source declares it)


def test_calls_in_instance_field_initializers_belong_to_the_type(tmp_path: Path) -> None:
    profile, defs = _profile(tmp_path)
    callee = PKG + "Item#start()."
    truth = so.Truth(defs, {(PKG + "Cart#count.", callee), (PKG + "Cart#LIMIT.", callee)},
                     [("Cart.java", 4, PKG + "Cart#count.", callee), ("Cart.java", 3, PKG + "Cart#LIMIT.", callee)],
                     set(), Counter())
    assert attribute_field_calls(truth, profile.def_filter) == 1
    assert truth.calls == {(PKG + "Cart#", callee), (PKG + "Cart#LIMIT.", callee)}  # a constant keeps its calls
