"""``impact`` follows callers of callers until there is none, and says when somebody asked it to stop earlier."""

from __future__ import annotations

import json
from itertools import pairwise
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import GraphStore
from code_intel.mcp.hubs import load_hubs, save_hubs
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.impact import _TIER_ORDER, _batch_bfs
from code_intel.mcp.tools.impact_answer import format_impact_answer
from code_intel.tests.test_tier_rule import _built, _graph

STEPS = ("price", "tax", "line", "total", "order", "page")
#: Each function calls the one before it; a test calls the last. grammar, files, the changed symbol, the test's file
CHAINS = {
    "python": (
        None,
        {
            "shop.py": "def price():\n    return 1\n" + "".join(f"\n\ndef {b}():\n    return {a}()\n" for a, b in pairwise(STEPS)),
            "tests/test_shop.py": "from shop import page\n\n\ndef test_page():\n    assert page() == 1\n",
        },
        "shop.py:price:Function",
        "tests/test_shop.py",
    ),
    "typescript": (
        "tree_sitter_typescript",
        {
            "package.json": '{"name": "shop"}',
            "shop.ts": "export function price() { return 1; }\n"
            + "".join(f"export function {b}() {{ return {a}(); }}\n" for a, b in pairwise(STEPS)),
            "shop.test.ts": 'import { page } from "./shop";\n\nfunction check() { page(); }\n\ntest("page", () => { check(); page(); });\n',
        },
        "shop.ts:price:Function",
        "shop.test.ts",
    ),
    "go": (
        "tree_sitter_go",
        {
            "go.mod": "module shop\n\ngo 1.22\n",
            "shop.go": "package shop\n\nfunc price() int { return 1 }\n"
            + "".join(f"\nfunc {b}() int {{ return {a}() }}\n" for a, b in pairwise(STEPS)),
            "shop_test.go": 'package shop\n\nimport "testing"\n\nfunc TestPage(t *testing.T) { page() }\n',
        },
        "shop.go:price:Function",
        "shop_test.go",
    ),
    "rust": (
        "tree_sitter_rust",
        {
            "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\n',
            "src/lib.rs": "pub fn price() -> i32 { 1 }\n" + "".join(f"pub fn {b}() -> i32 {{ {a}() }}\n" for a, b in pairwise(STEPS)),
            "tests/page.rs": "use shop::page;\n\n#[test]\nfn shows_the_page() { page(); }\n",
        },
        "src/lib.rs:price:Function",
        "tests/page.rs",
    ),
}


@pytest.mark.parametrize(("grammar", "files", "changed", "test"), CHAINS.values(), ids=CHAINS)
def test_a_test_six_calls_away_is_among_the_tests_to_run(tmp_path: Path, grammar: str | None, files, changed: str, test: str) -> None:
    if grammar:
        pytest.importorskip(grammar)
    adapter = _built(tmp_path, files)
    for source in (adapter, ServingGraph(adapter)):
        out = format_impact_answer(changed, source)
        assert f"Tests to run (1 file): {test}" in out and "farther away" not in out
        rows = {s["name"]: s["depth"] for found in _batch_bfs(source, changed).values() for s in found}
        assert {name: rows.get(name) for name in STEPS[1:]} == {name: n for n, name in enumerate(STEPS[1:], 1)}
        cut = format_impact_answer(changed, source, max_depth=3)
        assert "Tests to run" not in cut and "Users farther away than 3 steps are left out, as asked." in cut


def test_the_terminal_searches_to_the_end_too(tmp_path: Path) -> None:
    _, files, changed, test = CHAINS["python"]
    _built(tmp_path, files)

    def ask(*options: str) -> str:
        command = ["impact", changed, "--db", str(tmp_path / "out" / "graph.db"), "--repo", str(tmp_path / "repo"), *options]
        result = CliRunner().invoke(cli, command)
        assert result.exit_code == 0, result.output
        return result.output

    whole = json.loads(ask("--json"))
    assert (whole["depth"], whole["tests"]) == (None, [test])
    assert "dependents:" in ask() and "within" not in ask()
    assert "3 dependents within 3 hops:" in ask("--depth", "3")


def _rows(tiers) -> dict[str, tuple[str, int, float]]:
    return {s["name"]: (tier, s["depth"], round(s["path_confidence"], 6)) for tier in _TIER_ORDER for s in tiers[tier]}


def test_a_surer_path_counts_for_all_that_lies_behind_it(tmp_path: Path) -> None:
    """``near`` calls the seed by a guess; the way through ``one`` is longer and sure, and so are the callers of ``near``."""
    edges = [("near", "seed", 0.5), ("one", "seed", 1.0), ("near", "one", 1.0), ("behind", "near", 1.0), ("last", "behind", 0.5)]
    adapter, _ = _graph(tmp_path, edges)
    assert _rows(_batch_bfs(adapter, "a.py:seed:Function", 9)) == {
        "one": ("USE IT DIRECTLY", 1, 1.0),
        "near": ("LIKELY AFFECTED", 1, 1.0),
        "behind": ("LIKELY AFFECTED", 2, 1.0),
        "last": ("LIKELY AFFECTED", 3, 0.5),
    }


def test_a_circle_of_calls_ends_and_all_readers_agree(tmp_path: Path) -> None:
    ring = [(f"f{n}", f"f{n - 1}", 0.9) for n in range(1, 9)]
    adapter, graph = _graph(tmp_path, [("f1", "seed", 0.9), ("side", "seed", 1.0), *ring[1:], ("f1", "f8", 1.0), ("seed", "f8", 1.0)])
    alone = _rows(_batch_bfs(adapter, "a.py:seed:Function"))
    assert {name: depth for name, (_, depth, _) in alone.items()} == {"side": 1, **{f"f{n}": n for n in range(1, 9)}}
    save_hubs(graph, tmp_path)
    hubs, _ = load_hubs(tmp_path)
    assert _rows(hubs["a.py:seed:Function"]) == alone == _rows(_batch_bfs(ServingGraph(adapter), "a.py:seed:Function"))


def test_the_shortcuts_answer_only_the_whole_search(tmp_path: Path) -> None:
    adapter, graph = _graph(tmp_path, [("a", "seed", 1.0), ("b", "seed", 1.0), ("c", "a", 1.0), ("d", "c", 1.0), ("e", "d", 1.0)])
    save_hubs(graph, tmp_path)
    reader: GraphStore = adapter
    reader.impact_hubs, reader.process_names = load_hubs(tmp_path)  # type: ignore[attr-defined]
    assert set(_rows(_batch_bfs(reader, "a.py:seed:Function"))) == {"a", "b", "c", "d", "e"}
    assert set(_rows(_batch_bfs(reader, "a.py:seed:Function", 3))) == {"a", "b", "c", "d"}
