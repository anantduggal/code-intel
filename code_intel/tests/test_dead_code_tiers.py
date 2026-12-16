"""Confirmed dead means nothing refers to the symbol; what only dead code refers to is listed as unreachable.

Deleting a confirmed symbol on its own leaves no dangling name; an unreachable one goes with the dead code that refers
to it (docs/decisions/0072-dead-code-tiers.md). Both stay ``dead_status: "dead"`` in the graph.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.db import KuzuAdapter
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.tools.dead_code import dead_code_data, format_dead_code
from code_intel.tests.graph_fixture import build_python_graph

LEGACY = (
    "def _format_line(item):\n"
    "    return str(item)\n"
    "\n\n"
    "def _pad(text):\n"
    "    return text.ljust(8)\n"
    "\n\n"
    "def render_legacy(items):\n"
    "    fmt = _format_line\n"
    "    return [_pad(fmt(i)) for i in items]\n"
    "\n\n"
    "class LegacyReport:\n"
    "    def summary(self):\n"
    "        return 'legacy'\n"
    "\n"
    "    def footer(self):\n"
    "        return ''\n"
)
# summary is a common name: live code reads it on another object, which does not make LegacyReport.summary run
APP = "def report(stats):\n    return stats.summary()\n\n\nreport(None)\n"


def _meta(graph: KnowledgeGraph, node_id: str) -> dict:
    node = graph.get_node(node_id)
    assert node is not None, node_id
    return node.metadata or {}


def _detail(graph: KnowledgeGraph, node_id: str) -> tuple[str, str]:
    meta = _meta(graph, node_id)
    return meta.get("dead_status", ""), meta.get("dead_detail", "")


def test_a_symbol_nothing_refers_to_is_confirmed(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"shop/legacy.py": LEGACY, "shop/app.py": APP})
    assert _detail(graph, "shop/legacy.py:render_legacy:Function") == ("dead", "confirmed")
    assert _detail(graph, "shop/legacy.py:LegacyReport:Class") == ("dead", "confirmed")
    # a method of a dead class whose name nothing reads: deleting it alone is safe too
    assert _detail(graph, "shop/legacy.py:LegacyReport.footer:Method") == ("dead", "confirmed")


def test_a_symbol_only_dead_code_calls_or_reads_is_unreachable(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"shop/legacy.py": LEGACY, "shop/app.py": APP})
    assert _detail(graph, "shop/legacy.py:_pad:Function") == ("dead", "orphaned_chain")  # called by dead code
    assert _detail(graph, "shop/legacy.py:_format_line:Function") == ("dead", "orphaned_chain")  # read by dead code


def test_a_method_of_a_dead_class_whose_name_is_read_elsewhere_is_unreachable(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path, {"shop/legacy.py": LEGACY, "shop/app.py": APP})
    assert _detail(graph, "shop/legacy.py:LegacyReport.summary:Method") == ("dead", "orphaned_chain")
    evidence = _meta(graph, "shop/legacy.py:LegacyReport.summary:Method")["dead_evidence"]
    assert "its class LegacyReport is dead, so it cannot run (its name is read at report at shop/app.py:2)" in evidence


def test_the_tool_lists_the_unreachable_tier_after_the_confirmed_one(tmp_path: Path) -> None:
    graph = build_python_graph(tmp_path / "repo", {"shop/legacy.py": LEGACY, "shop/app.py": APP})
    db = KuzuAdapter(tmp_path / "graph.db")
    db.init_db()
    db.bulk_load(graph)
    data = dead_code_data(db)
    assert {s["name"] for s in data["confirmed"]} == {"render_legacy", "LegacyReport", "footer"}
    assert {s["name"] for s in data["unreachable"]} == {"_format_line", "_pad", "summary"}
    assert data["counts"]["confirmed"] == 3 and data["counts"]["unreachable"] == 3
    out = format_dead_code(db, None, "", include_hints=False)
    assert isinstance(out, str)
    assert out.startswith("# Dead code: 3 confirmed in 1 files; 3 unreachable")
    assert out.index("## Confirmed dead (3)") < out.index("## Unreachable (3)")
    assert "_Only dead code refers to these: delete them together with it._" in out


def _loaded(tmp_path: Path, files: dict[str, str]) -> KuzuAdapter:
    graph = build_python_graph(tmp_path / "repo", files)
    db = KuzuAdapter(tmp_path / "graph.db")
    db.init_db()
    db.bulk_load(graph)
    return db


def test_the_two_dead_tiers_share_one_limit(tmp_path: Path) -> None:
    # they split what used to be one list: a limit of 2 lists 2 symbols, not 2 per tier
    out = format_dead_code(_loaded(tmp_path, {"shop/legacy.py": LEGACY, "shop/app.py": APP}), None, "", include_hints=False, limit=2)
    assert isinstance(out, str)
    assert sum(line.startswith("- L") for line in out.splitlines()) == 2
    assert "## Unreachable (3)" in out and "... 3 more" in out


def test_the_hints_count_the_unreachable_tier(tmp_path: Path) -> None:
    files = {
        "shop/legacy.py": "from shop.helpers import pad\n\n\ndef render_legacy(x):\n    return pad(x)\n",
        "shop/helpers.py": "def pad(x):\n    return x\n",
    }
    out = format_dead_code(_loaded(tmp_path, files), "shop/helpers.py", "", include_hints=True)
    assert isinstance(out, str)
    assert "## Unreachable (1)" in out
    assert "No dead code detected" not in out
    assert "Delete the 1 unreachable symbol(s) together with the dead code that refers to them" in out
