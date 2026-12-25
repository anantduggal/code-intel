"""code_intel/scip/decode.py reads a SCIP index, a protobuf file, without a protobuf library."""

from __future__ import annotations

from pathlib import Path

from code_intel.scip.decode import DEFINITION, Document, Occurrence, SymbolInfo, descriptor_class, descriptor_name, load_index
from code_intel.tests.test_scip_overlay import _len, _varint


def _int(num: int, value: int) -> bytes:
    return _varint(num << 3) + _varint(value)


def _packed(num: int, values: list[int]) -> bytes:
    return _len(num, b"".join(map(_varint, values)))


def test_ranges_of_both_forms_symbols_and_the_tool_are_read(tmp_path: Path) -> None:
    """Newer indexers leave the packed range empty and send typed range messages (fields 8 to 11)."""
    packed = [
        _packed(1, [2, 7, 12]) + _len(2, b"shop place().") + _int(3, DEFINITION) + _packed(7, [2, 0, 6, 1]),
        _packed(1, [3, 4, 9]) + _len(2, b"shop add().") + _packed(7, [3, 0, 28]),
        _packed(1, [4, 0, 5, 1]) + _len(2, b"shop Cart#"),
    ]
    one_line = _int(1, 29) + _int(2, 17) + _int(3, 32)
    more_lines = _int(1, 29) + _int(3, 33) + _int(4, 1)  # 29:0 to 33:1, a column of zero is left out
    typed = _len(8, one_line) + _len(2, b"shop Widget#") + _int(3, DEFINITION) + _len(11, more_lines)
    info = _len(1, b"shop place().") + _int(5, 17) + _len(6, b"place")
    document = _len(1, b"src/lib.rs") + _len(4, b"rust") + b"".join(_len(2, o) for o in [*packed, typed]) + _len(3, info)
    path = tmp_path / "index.scip"
    path.write_bytes(_len(1, _len(2, _len(1, b"rust-analyzer") + _len(2, b"1.2"))) + _len(2, document) + _len(2, _len(1, b"src/cart.rs")))
    index = load_index(path)
    assert (index.tool, index.version) == ("rust-analyzer", "1.2")
    assert index.documents == [
        Document(
            "src/lib.rs",
            "rust",
            [
                Occurrence(2, 7, 2, 12, "shop place().", DEFINITION, (2, 0, 6, 1)),
                Occurrence(3, 4, 3, 9, "shop add().", 0, (3, 0, 3, 28)),
                Occurrence(4, 0, 5, 1, "shop Cart#", 0),
                Occurrence(29, 17, 29, 32, "shop Widget#", DEFINITION, (29, 0, 33, 1)),
            ],
            [SymbolInfo("shop place().", 17, "place")],
        ),
        Document("src/cart.rs"),
    ]
    assert [o.is_definition for o in index.documents[0].occurrences] == [True, False, False, True]


def test_a_symbol_says_its_kind_and_name() -> None:
    said = {
        s: (descriptor_class("rust-analyzer cargo x 0.1 " + s), descriptor_name("rust-analyzer cargo x 0.1 " + s))
        for s in ("lib/impl#[Cart][Priced]price().", "lib/Cart#", "m/", "shop_test!")
    }
    assert said == {
        "lib/impl#[Cart][Priced]price().": ("method", "price"),
        "lib/Cart#": ("type", "Cart"),
        "m/": ("namespace", "m"),
        "shop_test!": ("macro", "shop_test"),
    }
