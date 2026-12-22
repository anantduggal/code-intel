"""The impact of many symbols at once is, for each, its impact alone, and reads the graph once a level."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.db import KuzuAdapter
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.impact import _batch_bfs, batch_bfs_each
from code_intel.tests.graph_fixture import build_python_graph

FILES = {
    "shop/tax.py": "class Rule:\n    def rate(self):\n        return 1\n\n\ndef tax(rule: Rule):\n    return rule.rate()\n",
    "shop/cart.py": "from shop.tax import Rule, tax\n\n\nclass Cart:\n    def total(self):\n        return tax(Rule())\n",
    "shop/api.py": "from shop.cart import Cart\n\n\ndef pay():\n    return Cart().total()\n\n\ndef again():\n    return pay()\n",
}


@pytest.mark.parametrize("served", [False, True], ids=["database", "served"])
def test_many_at_once_is_each_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, served: bool) -> None:
    graph = build_python_graph(tmp_path / "repo", FILES)
    adapter = KuzuAdapter(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    source = ServingGraph(adapter) if served else adapter
    ids = sorted(n.id for n in graph.iter_nodes())
    alone = {i: _batch_bfs(source, i, 3) for i in ids}
    asked: list[str] = []
    query = adapter.query
    monkeypatch.setattr(adapter, "query", lambda cypher, parameters=None: asked.append(cypher) or query(cypher, parameters))
    together = batch_bfs_each(source, ids, 3)

    def rows(tiers: dict) -> dict:
        return {tier: sorted((s["id"], s["depth"], s["via"], s["path_confidence"]) for s in found) for tier, found in tiers.items()}

    assert {i: rows(t) for i, t in together.items()} == {i: rows(t) for i, t in alone.items()}
    assert any(rows(t)["WILL BREAK"] for t in together.values())
    assert len(asked) <= (0 if served else 5)  # two for members (a file's, then its classes'), one for each of three levels
