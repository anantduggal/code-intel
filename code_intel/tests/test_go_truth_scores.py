"""eval/oracle/go_truth.py scores a graph's Go calls against the table of golang.org/x/tools' callgraph."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_intel.tests.graph_fixture import build_graph
from eval.oracle.go_truth import load_truth, main, normalise

pytestmark = pytest.mark.measuring
pytest.importorskip("tree_sitter_go")

FILES = {
    "go.mod": "module example.com/shop\n\ngo 1.22\n",
    "cart/cart.go": "package cart\n\ntype Cart struct{}\n\nfunc NewCart() *Cart { return &Cart{} }\n\nfunc (c *Cart) Add() {}\n\n"
    "func (c *Cart) Total() int { return 0 }\n",
    "orders/orders.go": 'package orders\n\nimport "example.com/shop/cart"\n\n'
    "var first = cart.NewCart()\n\nfunc Place() int {\n\tc := cart.NewCart()\n\tc.Add()\n\treturn c.Total()\n}\n",
    "orders/orders_test.go": 'package orders\n\nimport "example.com/shop/cart"\n\nfunc order() { cart.NewCart() }\n',
}


def test_the_table_is_read_and_the_command_scores_a_graph(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert normalise("(*example.com/shop/cart.Cart).Add") == "example.com/shop/cart.Cart.Add"
    assert normalise("example.com/shop/orders.Place$1$2") == "example.com/shop/orders.Place"
    assert normalise("example.com/shop/cart.Map[string]") == "example.com/shop/cart.Map"
    assert normalise("example.com/shop/cart.Map[[]string]") == "example.com/shop/cart.Map"
    assert normalise("(*example.com/shop/cart.Set[map[string][]int]).Add") == "example.com/shop/cart.Set.Add"
    fx = tmp_path / "fx"
    fx.mkdir()
    (fx / "go.mod").write_text("module example.com/shop\n")
    rows = [
        "example.com/shop/orders.Place\texample.com/shop/cart.NewCart\tx.go:1:1\tstatic",
        "example.com/shop/orders.Place$1\t(*example.com/shop/cart.Cart).Add\tx.go:2:1\tstatic",
        "example.com/shop/orders.Place\texample.com/shop/orders.Place$1\tx.go:3:1\tstatic",
        "example.com/shop/orders.Place\t(*example.com/shop/cart.Cart).Total\tx.go:4:1\tdynamic",
        "example.com/shop/orders.Place\tfmt.Println\tx.go:5:1\tstatic",
    ]
    (fx / "vta.tsv").write_text("\n".join(rows) + "\n")
    (fx / "static.tsv").write_text(rows[0] + "\n")
    static_sites, notes = load_truth(fx / "vta.tsv", "example.com/shop", static_only=True)
    assert static_sites == {
        ("example.com/shop/orders.Place", "example.com/shop/cart.NewCart"),
        ("example.com/shop/orders.Place", "example.com/shop/cart.Cart.Add"),
    }
    assert notes["closure_callee"] == 1
    build_graph(tmp_path, FILES)
    capsys.readouterr()
    assert main(["--graph", str(tmp_path / "out"), "--truth", str(fx), "--json"]) == 0
    said = json.loads(capsys.readouterr().out)
    assert {k: [said[k][n] for n in ("truth", "pred", "hit", "precision", "recall")] for k in ("static_sites", "all")} == {
        "static_sites": [2, 3, 2, 0.6667, 1.0],
        "all": [3, 3, 3, 1.0, 1.0],
    }
    # what a package's variable calls has no function around it, and the table is made without the tests
    assert (said["pred_tiers"]["file_caller"], said["pred_tiers"]["test_caller"]) == (1, 1)
    assert main(["--graph", str(tmp_path / "out"), "--truth", str(fx)]) == 0
    told = " ".join(capsys.readouterr().out.split())
    assert "vs static_sites truth 2 hit 2 precision 0.6667 recall 1.0" in told and "vs all truth 3 hit 3 precision 1.0 recall 1.0" in told
