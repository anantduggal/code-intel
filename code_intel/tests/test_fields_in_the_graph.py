"""Fields, and who reads and sets them, are in the graph for the question about a value. Every other answer stays as it was."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.cli_graph.resolve import resolve
from code_intel.constants import ASIDE_EDGES, MAY_RUN, EdgeType, NodeKind
from code_intel.db import LINKS, GraphStore
from code_intel.freshness.refresh import cascade_files
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.resolve import _named, resolve_symbol
from code_intel.mcp.serving import ServingGraph, serving_graph
from code_intel.mcp.tools.context import _query_outgoing_edges, format_context
from code_intel.mcp.tools.impact import who_reaches
from code_intel.models import Edge, Node
from code_intel.tests.differential import load
from code_intel.tests.graph_fixture import build_graph
from code_intel.tests.test_skills_sites_languages import committed_repo
from pipeline.build import POST_CALLS
from pipeline.community import leiden_network
from pipeline.invariants import check_invariants
from pipeline.symbol_table import SymbolTable
from pipeline.workspace_graph import RepoGraph, WorkspaceGraph
from search.symbols import SymbolIndex
from search.text_repr import generate_text_representations

FILES = {
    "shop.py": (
        "class Till:\n    total: int = 5\n\n    def pay(self):\n        self.total = 4\n        return check(self)\n\n\n"
        "def check(till):\n    return till.total\n\n\ndef never():\n    return 1\n"
    ),
    "desk.py": "def price():\n    return 1\n\n\nclass Desk:\n    low: int = price()\n    high: int = price()\n",
    "test_shop.py": "from shop import Till\n\n\ndef test_pay():\n    assert Till().pay() == 4\n",
}
TILL, PAY, CHECK = "shop.py:Till:Class", "shop.py:Till.pay:Method", "shop.py:check:Function"
QUESTIONS = [
    ("callers", "never"),
    ("impact", "Till"),
    ("impact", "shop.py"),
    ("tests-for", "Till"),
    ("tests-for", "shop.py"),
    ("overview", "shop.py"),
    ("trace", "test_pay", "check"),
    ("where", "check"),
    ("dead",),
]


def _with_fields(graph: KnowledgeGraph, *_: object) -> KnowledgeGraph:
    """As a language puts them in: also one that has the name of a function."""
    for name, default in (("total", "5"), ("check", "None")):
        id_ = f"shop.py:Till.{name}:Field"
        about = {"owner": TILL, "type": "int", "default": default}
        graph.add_node(
            Node(id_, name, NodeKind.FIELD, "shop.py", 2, 2, qualified_name=f"Till.{name}", source=f"{name}: int", metadata=about)
        )
        graph.add_edge(Edge(CHECK, id_, EdgeType.READS, 1.0, {"lines": [10]}))
        graph.add_edge(Edge(PAY, id_, EdgeType.WRITES, 1.0, {"lines": [5], "values": [[5, "4"]]}))
    for line, name in ((6, "low"), (7, "high")):
        about = {"owner": "desk.py:Desk:Class", "type": "int", "default": "price()"}
        graph.add_node(Node(f"desk.py:Desk.{name}:Field", name, NodeKind.FIELD, "desk.py", line, line, metadata=about))
    return graph


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """The database of the same project without fields, and with them."""
    base = tmp_path_factory.mktemp("fields")
    repo = committed_repo(base / "repo", FILES)
    overlays: dict[str, tuple[Callable[..., KnowledgeGraph], ...]] = {"without": (), "with": (_with_fields,)}
    for name, overlay in overlays.items():
        token = POST_CALLS.set(overlay)
        try:
            run = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(base / name / "graph.db")])
        finally:
            POST_CALLS.reset(token)
        assert run.exit_code == 0, run.output
    return base / "without" / "graph.db", base / "with" / "graph.db"


def _graph(db: Path) -> KnowledgeGraph:
    return load(db)


def test_ambiguous_typescript_field_places_keep_their_impact_route(tmp_path: Path) -> None:
    graph = build_graph(
        tmp_path,
        {
            "prices.ts": """
export class Box { price = 1; }
export class Cart { price = 2; }
export function read(value: Box | Cart) { return value.price; }
export function write(value: Box | Cart) { value.price = 3; }
""",
        },
    )
    target = "prices.ts:Box.price:Field"
    assert {e.type: e.confidence for e in graph.iter_edges() if e.target_id == target and e.type in ASIDE_EDGES} == {
        EdgeType.READS: MAY_RUN,
        EdgeType.WRITES: MAY_RUN,
    }
    with GraphStore(tmp_path / "out/graph.db") as db:
        db.init_db(read_only=True)
        for view in (db, ServingGraph(db)):
            rows, _ = who_reaches(target, view)
            assert {row["name"]: row["possible"] for row in rows} == {"read": False, "write": False}


@pytest.mark.parametrize("question", QUESTIONS, ids=" ".join)
def test_no_other_answer_changes(built: tuple[Path, Path], question: tuple[str, ...]) -> None:
    answers = []
    for db in built:
        run = CliRunner().invoke(cli, [*question, "--db", str(db)])
        assert run.exit_code == 0, run.output
        answers.append(re.sub(r"\d+(\.\d+)? ?m?s\b", "", run.output.replace(str(db.parent), "")))  # without the time it took
    assert answers[0] == answers[1]


def test_a_call_in_the_line_of_a_field_is_its_class_s(built: tuple[Path, Path]) -> None:
    repo = built[0].parent.parent / "repo"
    without, with_ = (CliRunner().invoke(cli, ["sites", "price", "--repo", str(repo), "--db", str(db)]).output for db in built)
    assert with_ == without and without.count("in Desk") == 2, with_


def test_search_and_the_names_know_no_fields(built: tuple[Path, Path]) -> None:
    without, with_ = map(_graph, built)
    assert generate_text_representations(with_) == generate_text_representations(without)
    assert SymbolIndex.from_graph(with_).entries == SymbolIndex.from_graph(without).entries


def test_the_groups_know_no_fields(built: tuple[Path, Path]) -> None:
    without, with_ = map(_graph, built)
    assert leiden_network(with_) == leiden_network(without)


def test_a_name_leads_to_no_field_without_the_list_of_names(built: tuple[Path, Path]) -> None:
    db = GraphStore(built[1])
    db.init_db(read_only=True)
    try:
        for graph in (db, serving_graph(db)):
            assert _named("check", graph, None) == [CHECK]
            assert _named("total", graph, None) == []
    finally:
        db.close()


def test_who_reads_a_field_is_read_again_when_it_goes(built: tuple[Path, Path]) -> None:
    graph, total = _graph(built[1]), "shop.py:Till.total:Field"
    graph.add_node(Node("other.py:sum_up:Function", "sum_up", NodeKind.FUNCTION, "other.py", 1, 2))
    graph.add_node(Node("more.py:set_up:Function", "set_up", NodeKind.FUNCTION, "more.py", 1, 2))
    graph.add_edge(Edge("other.py:sum_up:Function", total, EdgeType.READS, 1.0, {"lines": [2]}))
    graph.add_edge(Edge("more.py:set_up:Function", total, EdgeType.WRITES, 1.0, {"lines": [2]}))
    assert cascade_files(graph, {total}) == {"shop.py", "other.py", "more.py"}


def test_a_field_moves_with_its_class(built: tuple[Path, Path]) -> None:
    """Into a workspace. What Rust keeps as ``owner`` of a function is a name, and stays."""
    graph = _graph(built[1])
    graph.add_node(Node("a.rs:new:Function", "new", NodeKind.FUNCTION, "a.rs", 1, 2, metadata={"owner": "Till"}))
    whole = WorkspaceGraph()
    whole.add(RepoGraph("shop", "apps/shop/", graph, SymbolTable()))
    about = {node.id: node.metadata or {} for node in whole.graph.iter_nodes()}
    assert about["apps/shop/shop.py:Till.total:Field"]["owner"] == f"apps/shop/{TILL}"
    assert about["apps/shop/a.rs:new:Function"]["owner"] == "Till"


def test_the_context_of_a_field_names_who_sets_and_who_reads_it(built: tuple[Path, Path]) -> None:
    with GraphStore(built[1]) as store:
        store.init_db(read_only=True)
        said = format_context("shop.py:Till.total:Field", store, "", include=["callers"])
    assert re.search(r"Set by.*\n.*Till\.pay", said) and re.search(r"Read by.*\n.*check", said), said


def test_the_context_of_a_function_lists_no_fields(built: tuple[Path, Path]) -> None:
    db = GraphStore(built[1])
    db.init_db(read_only=True)
    try:
        for graph in (db, serving_graph(db)):
            assert not _query_outgoing_edges(graph, CHECK).keys() & {kind.value for kind in ASIDE_EDGES}
    finally:
        db.close()


def test_who_sets_a_field_is_one_step_in_the_stored_graph(built: tuple[Path, Path]) -> None:
    db = GraphStore(built[1])
    db.init_db(read_only=True)
    try:
        ways = f"SELECT a.id FROM {LINKS} WHERE b.id = :id AND r.type = :type"
        found = {kind: db.query(ways, {"id": "shop.py:Till.total:Field", "type": kind.value}) for kind in ASIDE_EDGES}
    finally:
        db.close()
    assert {kind: [row[0] for row in rows] for kind, rows in found.items()} == {EdgeType.READS: [CHECK], EdgeType.WRITES: [PAY]}
    assert check_invariants(_graph(built[1])) == []


@pytest.mark.parametrize(
    ("files", "asked", "meant"),
    [
        (  # a class in a test has the name of the one in the program
            {
                "src/errors.ts": "export class AppError extends Error {\n  code = 1;\n}\n",
                "test/errors.test.ts": 'describe("errors", () => {\n  class AppError extends Error {\n    code = 2;\n  }\n  new AppError();\n});\n',
            },
            "AppError.code",
            "src/errors.ts:AppError.code:Field",
        ),
        (  # the first `T` has the field from its base, and the second one has its own
            {
                "src/a.ts": "export class Base {\n  id = 1;\n}\nexport function first(flag: boolean) {\n"
                "  if (flag) {\n    class T extends Base {}\n    return new T().id;\n  }\n"
                "  class T {\n    id = 2;\n  }\n  return new T().id;\n}\n",
            },
            "T.id",
            "src/a.ts:Base.id:Field",
        ),
        (  # two functions declare a type each
            {
                "go.mod": "module shop\n\ngo 1.22\n",
                "a.go": "package shop\n\nfunc One() int {\n\ttype args struct{ x int }\n\treturn args{1}.x\n}\n\n"
                "func Two() int {\n\ttype args struct{ x, y int }\n\treturn args{1, 2}.x\n}\n",
            },
            "args.x",
            "a.go:args.x:Field",
        ),
    ],
    ids=["TypeScript", "TypeScript, from a base", "Go"],
)
def test_a_number_is_left_out_of_a_name_in_rust_alone(tmp_path: Path, files: dict[str, str], asked: str, meant: str) -> None:
    """There it stands for a system. Elsewhere the numbered type is another one, in a function or a test, and who asked for the one of the
    program had to choose between them, or was told of the other."""
    repo = committed_repo(tmp_path / "repo", files)
    db = tmp_path / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    store = GraphStore(db)
    store.init_db(read_only=True)
    numbered = [row[0] for row in store.query("SELECT id FROM CodeNode WHERE kind = 'Field' AND id LIKE '%#%.%'")]
    assert numbered, "nothing here has a number: the case is gone"
    assert resolve(store, asked).node_id == resolve_symbol(asked, store, None).node_id == meant
    for each in numbered:  # with its number it is found as before
        assert resolve(store, each).node_id == resolve_symbol(each.split(":")[1], store, None).node_id == each
