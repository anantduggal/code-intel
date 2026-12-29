"""Deep generated code keeps its calls, including the one a change breaks."""

from pathlib import Path

import pytest
from tree_sitter import Parser

from code_intel.constants import EdgeType
from code_intel.graph import places_of
from code_intel.review.engine import review
from code_intel.tests.graph_fixture import build_graph, write_repo
from code_intel.tests.review_fixture import git
from pipeline.ts_parser import TSX_LANGUAGE, _has_jsx_return


@pytest.mark.parametrize("shape", ["arms", "blocks", "sum", "chain"])
def test_every_call_survives(tmp_path: Path, shape: str) -> None:
    count = 600
    functions = [f"f{i}" for i in range(count)]
    library = "\n".join(f"export function {name}() {{ return 1 }}" for name in functions)
    calls = [f"lib.{name}()" for name in functions]
    expected = {f"lib.ts:{name}:Function" for name in functions}
    if shape == "arms":
        body = " else ".join(f"if (x === {i}) {call};" for i, call in enumerate(calls))
    elif shape == "blocks":
        body = "".join("{" + call + ";" for call in calls) + "}" * count
    elif shape == "sum":
        body = "return " + "+".join(calls)
    else:
        library = "export class Link {\n" + "\n".join(f"{name}(): Link {{ return this }}" for name in functions) + "\n}"
        body = "new lib.Link()" + "".join(f".{name}()" for name in functions)
        expected = {f"lib.ts:Link.{name}:Method" for name in functions} | {"lib.ts:Link:Class"}
    source = "import * as lib from './lib';\nexport function long(x: number) {\n" + body + "\n}"
    graph = build_graph(tmp_path, {"lib.ts": library, "main.ts": source})
    assert {e.target_id for e in graph.get_edges(EdgeType.CALLS) if e.source_id == "main.ts:long:Function"} == expected


def test_deep_read_sees_the_last_assignment_and_restores_the_outer_binding(tmp_path: Path) -> None:
    source = (
        """
class A { run() {} }
class B { run() {} }
class C { run() {} }
export function long() {
    let item = new A()
    item = new B()
"""
        + "{" * 1500
        + "item.run(); { const item = new C(); item.run(); }"
        + "}" * 1500
        + "item.run(); }"
    )
    graph = build_graph(tmp_path, {"main.ts": source})
    assert {e.target_id: len(places_of(e.metadata)) for e in graph.get_edges(EdgeType.CALLS) if e.target_id.endswith(":Method")} == {
        "main.ts:B.run:Method": 2,
        "main.ts:C.run:Method": 1,
    }


def test_review_reaches_a_deep_literal(tmp_path: Path) -> None:
    source = "import type { Order } from './order';\nexport function long() {\n" + "{" * 600
    source += "\nconst order: Order = { id: 1, total: 2 };\n" + "}" * 601
    repo = write_repo(tmp_path / "repo", {"order.ts": "export interface Order { id: number; total: number }", "pay.ts": source})
    git(repo, "commit", "-qm", "base")
    (repo / "order.ts").write_text("export interface Order { id: number }")
    git(repo, "commit", "-qam", "remove total")
    report = review(repo, "HEAD~1..HEAD")
    assert any(p.path == "pay.ts" and p.line == 4 for f in report.findings if f.severity == "error" for p in f.places)


@pytest.mark.parametrize("nested", [True, False])
def test_jsx_returns_belong_to_their_own_function(nested: bool) -> None:
    code = "return <View/>"
    if nested:
        code = "function inner() {" + code + "}"
    tree = Parser(TSX_LANGUAGE).parse(("function outer()" + "{" * 1500 + code + "}" * 1500).encode())
    assert not tree.root_node.has_error
    assert _has_jsx_return(tree.root_node.named_children[0].child_by_field_name("body")) is not nested
