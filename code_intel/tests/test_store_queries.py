"""What a query must say so that SQLite means what the code means: empty values, letters, parts of a text, both ends of a link."""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from code_intel.advanced.changes import _neighbours
from code_intel.advanced.graphview import StoreView
from code_intel.advanced.overview import overview
from code_intel.advanced.resolve import node_infos, resolve
from code_intel.advanced.trace import _expand
from code_intel.cli_graph.queries import where_data
from code_intel.cli_graph.resolve import caller_counts, find_by_name
from code_intel.constants import CONSTRUCTOR_INIT, EdgeType, NodeKind
from code_intel.db import GraphStore, by_place, surest_first
from code_intel.explorer import page
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools.api_surface import _endpoints_matching
from code_intel.mcp.tools.context import _query_callers_callees
from code_intel.mcp.tools.coupling import _query_coupling
from code_intel.mcp.tools.dead_code import _query_dead_symbols
from code_intel.mcp.tools.impact import _batch_query_callers
from code_intel.models import Edge, Node

F, M, C = NodeKind.FUNCTION, NodeKind.METHOD, NodeKind.CLASS


def _id(name: str, kind: NodeKind = F, path: str = "a.py") -> str:
    return f"{path}:{name}:{kind.value}"


@pytest.fixture(scope="module")
def store(tmp_path_factory: pytest.TempPathFactory) -> Iterator[GraphStore]:
    graph = KnowledgeGraph()

    def add(name: str, kind: NodeKind = F, path: str = "a.py", line: int | None = 1, **more) -> str:
        node_id = _id(name, kind, path)
        graph.add_node(
            Node(node_id, name.rsplit(".", 1)[-1], kind, path, start_line=line, end_line=line, qualified_name=f"m:{name}", **more)
        )
        return node_id

    def link(source: str, target: str, kind: EdgeType = EdgeType.CALLS, confidence: float | None = 1.0, **metadata) -> None:
        graph.add_edge(Edge(source, target, kind, confidence, metadata))  # type: ignore[arg-type]

    hub = add("hub", line=50)
    for name, line, confidence in (("late", 9, 0.9), ("no_line", None, 0.9), ("early", 2, 0.9), ("unsure", 1, 0.4), ("unknown", 3, None)):
        link(add(name, path="b.py", line=line), hub, confidence=confidence)
        link(hub, _id(name, path="b.py"), confidence=confidence)
    link(hub, hub)
    link(_id("early", path="b.py"), hub, EdgeType.USES_TYPE)
    for name in ("İstanbul", "ΟΔΟΣ", "Größe", "a_b", "axb", "A_B", "100%", "1000"):
        add(name, path="names.py", metadata={"dead_status": "dead"} if name == "a_b" else None)
    add("rust", path="src/lib.rs", decorators=["#[test]"])
    add("ruster", path="src/lib.rs.txt", decorators=["#[test]"])
    for name in ("a_b", "axb", "ab"):
        add(f"GET /v1/{name}", NodeKind.ENDPOINT, "api.py")
    # Base.run, and Child.run that overrides it; Child is built somewhere.
    base, child = add("Base", C, "c.py"), add("Child", C, "c.py")
    base_run, child_run = add("Base.run", M, "c.py"), add("Child.run", M, "c.py")
    init = add("Child.__init__", M, "c.py")
    for owner, member in ((base, base_run), (child, child_run), (child, init)):
        link(owner, member, EdgeType.DEFINES)
    link(child, base, EdgeType.EXTENDS)
    link(child, init, resolution_tier=CONSTRUCTOR_INIT)
    files = [add(name, NodeKind.FILE, name) for name in ("x.py", "y.py", "z.py")]
    link(files[0], files[1], EdgeType.COUPLED_WITH, 0.5, co_change_count=3)
    link(files[2], files[0], EdgeType.COUPLED_WITH, 0.7, co_change_count=5)
    link(files[1], files[2], EdgeType.COUPLED_WITH, 0.9, co_change_count=9)
    group = add("Shop", NodeKind.COMMUNITY, "", None, metadata={"member_count": 2})
    for member in (base_run, child_run):
        link(member, group, EdgeType.MEMBER_OF)
    link(child_run, base_run)
    with GraphStore(tmp_path_factory.mktemp("store") / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        yield db


def _names(rows) -> list[str]:
    return [r[0].split(":")[1] for r in rows]


def test_a_symbol_without_a_line_comes_after_those_with_one(store: GraphStore) -> None:
    assert _names(store.query(f"SELECT id FROM CodeNode WHERE file_path = 'b.py' ORDER BY {by_place()}")) == [
        "unsure", "early", "unknown", "late", "no_line",
    ]  # fmt: skip


def test_the_surest_link_comes_first_and_one_without_a_confidence_before_it(store: GraphStore) -> None:
    callers, callees = _query_callers_callees(store, _id("hub"), 10)
    expected = ["unknown", "hub", "early", "late", "no_line", "unsure"]
    assert [c["name"] for c in callers] == [c["name"] for c in callees] == expected
    served = ServingGraph(store)
    assert [n[1] for n, *_ in served.calls(_id("hub"), incoming=True)] == expected
    assert "IS NOT NULL" in surest_first("a")
    cut, _ = _query_callers_callees(store, _id("hub"), 2)
    assert [c["name"] for c in cut] == expected[:2]


@pytest.mark.parametrize("name", ["İstanbul", "ΟΔΟΣ", "Größe"])
def test_small_letters_are_those_of_python(store: GraphStore, name: str) -> None:
    found, how = find_by_name(store, name.lower())
    assert ([f["name"] for f in found], how) == ([name], "name-ci")
    assert [c.name for c in resolve(store, name.lower()).candidates] == [name]
    assert [d["name"] for d in where_data(store, name.lower()[1:])["definitions"]] == [name]


def test_a_part_of_a_text_is_taken_as_it_is_written(store: GraphStore) -> None:
    """Not as LIKE takes it: ``_`` is any letter there, ``%`` any text, and ``A`` the same as ``a``."""
    assert {d["name"] for d in where_data(store, "_")["definitions"]} >= {"a_b", "A_B"}
    assert "axb" not in {d["name"] for d in where_data(store, "a_")["definitions"]}
    assert [d["name"] for d in where_data(store, "0%")["definitions"]] == ["100%"]
    assert [e["name"] for e in _endpoints_matching(store, "/v1/a_", None)] == ["GET /v1/a_b"]
    assert len(_endpoints_matching(store, "*", None)) == 3
    assert [s["name"] for s in _query_dead_symbols(store, "names.py")] == ["a_b"]
    assert _query_dead_symbols(store, "NAMES.py") == [] == _query_dead_symbols(store, "names_py")


def test_a_file_is_known_by_the_end_of_its_path(store: GraphStore) -> None:
    assert StoreView(store).rust_attrs() == {_id("rust", path="src/lib.rs"): '["#[test]"]'}


def test_both_ends_of_a_link_are_asked_and_a_link_to_itself_counts_once(store: GraphStore) -> None:
    hub = node_infos(store, [_id("hub")])[_id("hub")]
    assert _neighbours(store, hub).keys() == {_id(n, path="b.py") for n in ("early", "late", "no_line", "unsure", "unknown")}
    pairs = _query_coupling(store, "x.py")
    assert [(p["other_file"], p["co_change_count"]) for p in pairs] == [("z.py", 5), ("y.py", 3)]


def test_impact_and_the_page_name_the_links_that_are_stored(tmp_path: Path) -> None:
    """With 2,049 symbols, where the store before this one (Kuzu, which read 2,048 rows at a time) took another symbol's row."""
    last = "2048"
    graph = KnowledgeGraph()
    for i in range(2049):
        graph.add_node(Node(str(i), str(i), F, "a.py", start_line=i))
    for source, target, kind in (("2", "1", EdgeType.CONTAINS), ("3", "1", EdgeType.CALLS), ("4", last, EdgeType.IMPORTS)):
        graph.add_edge(Edge(source, target, kind))
    with GraphStore(tmp_path / "graph.db") as store:
        store.init_db()
        store.bulk_load(graph)
        callers = _batch_query_callers(store, ["1", last])
        links = page.links_of(store, ["1", last], 10)
    assert sorted((r["id"], r["via"], r["target_id"]) for r in callers) == [("3", "CALLS", "1"), ("4", "IMPORTS", last)]
    assert links == [{"source": "3", "target": "1", "type": "CALLS"}, {"source": "4", "target": last, "type": "IMPORTS"}]


def test_yes_and_no_are_no_numbers(store: GraphStore) -> None:
    rows = _batch_query_callers(store, [_id("Child.__init__", M, "c.py"), _id("hub")])
    built = {r["id"]: r["constructs"] for r in rows}
    assert built[_id("Child", C, "c.py")] is True and built[_id("hub")] is False


def test_a_count_is_one_a_symbol_and_counts_links(store: GraphStore) -> None:
    assert caller_counts(store, [_id("hub"), _id("late", path="b.py"), "nobody"]) == {_id("hub"): 6, _id("late", path="b.py"): 1}


def test_a_method_reaches_the_one_that_overrides_it_and_back(store: GraphStore) -> None:
    base, child = _id("Base.run", M, "c.py"), _id("Child.run", M, "c.py")
    kinds: dict[str, str] = {}
    assert (base, child) in [(s, d) for s, d, _ in _expand(store, {base}, True, ("CALLS",), kinds)]
    assert (base, child) in [(s, d) for s, d, _ in _expand(store, {child}, False, ("CALLS",), kinds)]


def test_a_communitys_links_are_those_of_its_members(store: GraphStore) -> None:
    result = overview(store, "shop")
    assert result.scope is not None and result.scope.kind == "community"
    assert sorted(result.kinds.items()) == [("Method", 2)]


def _own_texts() -> Iterator[tuple[str, str]]:
    root = Path(__file__).resolve().parents[1]
    for path in sorted(root.rglob("*.py")):
        if "tests" in path.parts or path.name == "db.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        inner = {id(p) for n in ast.walk(tree) if isinstance(n, ast.JoinedStr) for p in ast.walk(n) if p is not n}
        for node in ast.walk(tree):
            if id(node) in inner or not isinstance(node, ast.Constant | ast.JoinedStr):
                continue
            parts = node.values if isinstance(node, ast.JoinedStr) else [node]
            text = "".join(str(p.value) if isinstance(p, ast.Constant) else "{}" for p in parts)
            if re.search(r"\b(SELECT|FROM|WHERE|ORDER BY)\b|\bMATCH \(", text) and re.search(
                r"\b(CodeNode|Link|CodeRelation)\b|\{\}", text
            ):
                yield f"{path.relative_to(root)}:{node.lineno}", text


def test_no_query_of_ours_leaves_these_rules() -> None:
    """LIKE and GLOB read signs; an order by line or confidence needs :func:`by_place` or :func:`surest_first`. And a query in the
    language of the store before this one, which a change from before it brings along without a conflict, fails when it is asked."""
    texts = list(_own_texts())
    assert len(texts) > 90
    wrong = {place: text for place, text in texts if re.search(r"\b(LIKE|GLOB|MATCH)\b", text) and ("SELECT" in text or "MATCH (" in text)}
    for place, text in texts:
        order = text.rpartition("ORDER BY")[2]
        named = "end_line - start_line" in order  # these have a line, or the condition before would not hold
        if "ORDER BY" in text and re.search(r"\b(start_line|confidence)\b", order) and " IS " not in order and not named:
            wrong[place] = text
    assert not wrong, json.dumps(wrong, indent=1)
