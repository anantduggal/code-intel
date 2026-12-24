"""eval/oracle/ts_truth.py scores a graph's TypeScript calls against the compiler's table."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node
from code_intel.tests.graph_fixture import build_graph
from eval.oracle.ts_truth import main, score, score_tests

pytestmark = pytest.mark.measuring

FILES = {
    "web/src/cart.ts": "export function total() { return 1; }\nexport function tax() { return 2; }\nexport function onlyTested() { return 3; }\n",
    "web/src/app.ts": 'import { total } from "./cart";\nexport function checkout() { return total(); }\n',
    "web/src/__tests__/cart.test.ts": """\
import { onlyTested, total } from "../cart";
function sumOf() { return total(); }
it("adds", () => { sumOf(); onlyTested(); });
""",
}


def _row(caller: tuple[str, str, int], callee: tuple[str, int]) -> dict[str, str]:
    file, name, line = caller
    return {
        "caller_file": file,
        "caller_name": name,
        "caller_line": str(line),
        "callee_file": "src/cart.ts",
        "callee_name": callee[0],
        "callee_line": str(callee[1]),
        "kind": "call",
        "site_line": "1",
    }


def test_the_command_and_the_test_scores_count_what_the_graph_has(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    graph = build_graph(tmp_path, FILES)
    checkout = ("src/app.ts", "checkout", 2)
    # The graph has no call of tax. A call outside every function counts for what is called, not for who calls.
    rows = [_row(checkout, ("total", 1)), _row(checkout, ("tax", 2)), _row(("src/app.ts", "<module>", 0), ("onlyTested", 3))]
    truth = tmp_path / "truth.tsv"
    truth.write_text("\n".join("\t".join(cells) for cells in (rows[0].keys(), *(r.values() for r in rows))) + "\n")
    capsys.readouterr()
    command = ["--graph", str(tmp_path / "out"), "--truth", str(truth), "--prefix", "web/", "--samples", "9"]
    assert main([*command, "--json"]) == 0
    said = json.loads(capsys.readouterr().out)
    assert {k: (said[k]["hit"], said[k]["n"]) for k in ("def_recall", "fn_recall", "fn_precision", "zero_caller")} == {
        "def_recall": (3, 3),
        "fn_recall": (1, 2),
        "fn_precision": (1, 1),
        "zero_caller": (1, 3),
    }
    assert (said["missed"], said["extra"]) == ([["web/src/app.ts:checkout:Function", "web/src/cart.ts:tax:Function"]], [])
    assert main(command) == 0
    told = " ".join(capsys.readouterr().out.split())
    assert "fn_recall 0.5 (1/2)" in told and "zero_caller 0.3333 (1/3)" in told
    assert "missed: web/src/app.ts:checkout:Function -> web/src/cart.ts:tax:Function" in told

    in_test = ("src/__tests__/cart.test.ts", "<module>", 0)
    rep = score_tests(graph, [_row(in_test, ("onlyTested", 3)), _row(in_test, ("total", 1))], "web/")
    assert {k: (rep[k]["hit"], rep[k]["n"]) for k in ("test_recall", "test_precision", "test_zero_caller")} == {
        "test_recall": (2, 2),
        "test_precision": (2, 2),
        "test_zero_caller": (0, 2),
    }


def test_truth_scorer_judges_only_edges_whose_caller_the_truth_covers() -> None:
    """With `--under`, the truth lists only the calls made from those packages, but it names callee files in other
    packages too. An edge between two of those callee files was judged anyway, and the truth has no row for it: on
    the held-out TanStack packages, query-core's internal calls scored as false positives (precision 0.35, really
    1.0). Precision must judge an edge only when its caller passes the scope the truth rows were filtered by."""
    g = KnowledgeGraph()
    for path, name, line in (("web/src/app.ts", "run", 1), ("core/src/cart.ts", "total", 1), ("core/src/cart.ts", "tax", 5)):
        g.add_node(
            Node(
                id=f"frontend/{path}:{name}:Function",
                name=name,
                kind=NodeKind.FUNCTION,
                file_path=f"frontend/{path}",
                start_line=line,
                end_line=line + 2,
            )
        )
    g.add_edge(Edge("frontend/web/src/app.ts:run:Function", "frontend/core/src/cart.ts:total:Function", EdgeType.CALLS))
    g.add_edge(Edge("frontend/core/src/cart.ts:total:Function", "frontend/core/src/cart.ts:tax:Function", EdgeType.CALLS))
    rows = [
        {
            "caller_file": "web/src/app.ts",
            "caller_name": "run",
            "caller_line": "2",
            "callee_file": "core/src/cart.ts",
            "callee_name": "total",
            "callee_line": "1",
            "kind": "call",
        },
        {
            "caller_file": "web/src/app.ts",
            "caller_name": "run",
            "caller_line": "2",
            "callee_file": "core/src/cart.ts",
            "callee_name": "tax",
            "callee_line": "5",
            "kind": "call",
        },
    ]
    unscoped = score(g, rows, "frontend/")
    assert unscoped["fn_precision"]["hit"] == 1 and unscoped["fn_precision"]["n"] == 2  # core -> core judged
    scoped = score(g, rows, "frontend/", caller_scope=lambda p: p.startswith("web/"))
    assert scoped["fn_precision"]["hit"] == 1 and scoped["fn_precision"]["n"] == 1
    assert scoped["fn_recall"] == unscoped["fn_recall"]
