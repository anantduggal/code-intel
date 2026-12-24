"""Skylos is a tool of the dead-code oracles (planted, history, deletion), as vulture is: its JSON findings land on
the same inventory keys, so the oracles compare code-intel with both competitors on the same symbols."""

from __future__ import annotations

from pathlib import Path

import pytest

from eval.dead.symbols import Index, inventory
from eval.dead.tools import ALL_TOOLS, skylos_flags, skylos_rows

pytestmark = pytest.mark.measuring

SHOP = """\
import json


def helper():
    count = 1
    return count


class Cart:
    def total(self):
        return 0
"""


def test_skylos_findings_land_on_inventory_keys(tmp_path: Path) -> None:
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "cart.py").write_text(SHOP)
    index = Index(inventory(tmp_path, ["shop/cart.py"]))
    payload = {
        "unused_functions": [
            {"file": str(tmp_path / "shop" / "cart.py"), "line": 4, "simple_name": "helper", "rule_id": "SKY-U001"},
            {"file": "shop/cart.py", "line": 10, "name": "Cart.total", "simple_name": "total", "rule_id": "SKY-U001"},
        ],
        "unused_imports": [{"file": "./shop/cart.py", "line": 1, "name": "json"}],
        "unused_variables": [{"file": "shop/cart.py", "line": 5, "name": "count"}],
        "unused_something_new": [{"file": "shop/cart.py", "line": 1}],
    }
    flags = {(f.name, f.kind): f for f in skylos_flags(skylos_rows(payload, tmp_path), index)}
    assert flags[("helper", "function")].key == "shop/cart.py::helper"
    assert flags[("total", "method")].key == "shop/cart.py::Cart.total"
    assert flags[("json", "import")].file == "shop/cart.py"
    assert flags[("count", "local")].key is None  # a function local: not a symbol the oracles grade
    assert {f.tier for f in flags.values()} == {"confirmed"}
    assert len(flags) == 4
    assert "skylos" in ALL_TOOLS


def test_a_skylos_line_range_counts_from_its_first_line(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def f():\n    return 1\n")
    payload = {"unused_functions": [{"file": str(tmp_path / "a.py"), "line": "1-2", "name": "f", "simple_name": "f"}]}
    assert [r["line"] for r in skylos_rows(payload, tmp_path)] == [1]
