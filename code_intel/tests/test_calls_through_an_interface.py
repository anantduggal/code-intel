"""A call to an interface's method may run the method of each type that fits: one step for every reader, never a sure one.

The graph has one certain link from the caller to the interface's method, and one IMPLEMENTS link from each method that
fits. The two together answer "who may run this" (``code_intel/dispatch.py``)."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from code_intel.advanced import trace as trace_module
from code_intel.advanced.graphview import MemoryView, StoreView
from code_intel.advanced.resolve import node_infos
from code_intel.advanced.tests_for import dependents
from code_intel.advanced.trace import find_paths, format_trace, trace
from code_intel.cli_graph.queries import callers_data, impact_data, where_data
from code_intel.cli_graph.render import Out, render_callers, render_impact
from code_intel.cli_graph.resolve import caller_counts
from code_intel.constants import MAY_RUN, EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.dispatch import HeldFits, StoredFits, called_through, may_run
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.hubs import load_hubs, save_hubs
from code_intel.mcp.serving import ServingGraph
from code_intel.mcp.tools import impact
from code_intel.mcp.tools.callers import format_callers
from code_intel.mcp.tools.context import format_context
from code_intel.mcp.tools.impact import _batch_bfs, _batch_query_callers, batch_bfs_each, callees_by_depth, format_impact
from code_intel.mcp.tools.impact_answer import format_callees, format_impact_answer
from code_intel.models import Edge, Node
from pipeline.symbol_table import SymbolTable
from pipeline.workspace_graph import RepoGraph, WorkspaceGraph

STORE = "a.go:Store:Interface"
LOAD = "a.go:Store.Load:Method"  # the interface's method, where the links of all that fit enter
AGAIN = "b.go:interface#7.Load:Method"  # another place that asks for the same methods
WRITE = "<external>:io.Writer.Write:ExternalModule"  # an interface outside the repository
DISK, TAPE, LOG = "a.go:Disk.Load:Method", "a.go:Tape.Load:Method", "a.go:Log.Write:Method"
NAMED, IN_PLACE, OUTSIDE = "a.go:Named:Function", "b.go:InPlace:Function", "a.go:Outside:Function"
DIRECT, GIVEN, MAIN = "a.go:Direct:Function", "a.go:Given:Function", "a.go:main:Function"
EITHER = "a.go:Either:Function"  # calls a value that has one of several types

LINKS = [
    (STORE, LOAD, EdgeType.DEFINES, 1.0),
    (DISK, LOAD, EdgeType.IMPLEMENTS, 0.5),
    (TAPE, LOAD, EdgeType.IMPLEMENTS, 0.5),
    (AGAIN, LOAD, EdgeType.IMPLEMENTS, 0.5),
    (LOG, WRITE, EdgeType.IMPLEMENTS, 0.5),
    (NAMED, LOAD, EdgeType.CALLS, 0.8),
    (GIVEN, LOAD, EdgeType.REFERENCES, 0.8),
    (IN_PLACE, AGAIN, EdgeType.CALLS, 0.8),
    (OUTSIDE, WRITE, EdgeType.CALLS, 0.8),
    (DIRECT, DISK, EdgeType.CALLS, 1.0),
    (DIRECT, LOAD, EdgeType.CALLS, 0.8),
    (MAIN, NAMED, EdgeType.CALLS, 1.0),
    (EITHER, WRITE, EdgeType.CALLS, 0.5),
]
MARKS = {LOAD: LOAD, AGAIN: LOAD, WRITE: WRITE}


def _graph(marks: dict[str, str] = MARKS) -> KnowledgeGraph:
    graph = KnowledgeGraph()
    for line, node_id in enumerate(dict.fromkeys(i for link in LINKS for i in link[:2]), 1):
        path, name, kind = node_id.split(":")
        mark = {"dispatches": marks[node_id]} if node_id in marks else None
        graph.add_node(Node(node_id, name.rsplit(".", 1)[-1], NodeKind(kind), path, start_line=line, metadata=mark))
    for link in LINKS:
        graph.add_edge(Edge(*link))
    return graph


@pytest.fixture(scope="module")
def db(tmp_path_factory: pytest.TempPathFactory) -> Iterator[GraphStore]:
    with GraphStore(tmp_path_factory.mktemp("graph") / "graph.db") as adapter:
        adapter.init_db()
        adapter.bulk_load(_graph())
        yield adapter


@pytest.fixture(scope="module", params=["database", "server"])
def store(db: GraphStore, request: pytest.FixtureRequest) -> GraphStore | ServingGraph:
    return db if request.param == "database" else ServingGraph(db)


def _callers(store: GraphStore | ServingGraph, *ids: str) -> dict[tuple[str, str], tuple[float, str | None]]:
    found: dict[tuple[str, str], tuple[float, str | None]] = {}
    for row in _batch_query_callers(store, list(ids)):
        key, new = (row["id"], row["target_id"]), (row["confidence"], row.get("through"))
        found[key] = max(found.get(key, new), new, key=lambda known: known[0])
    return found


def test_a_method_that_fits_has_the_callers_of_the_interface(store):
    assert _callers(store, TAPE) == {
        (NAMED, TAPE): (MAY_RUN, LOAD),
        (GIVEN, TAPE): (MAY_RUN, LOAD),
        (DIRECT, TAPE): (MAY_RUN, LOAD),
        (IN_PLACE, TAPE): (MAY_RUN, AGAIN),
    }
    assert _callers(store, LOG) == {(OUTSIDE, LOG): (MAY_RUN, WRITE), (EITHER, LOG): (0.5, WRITE)}


def test_a_call_that_names_the_method_stays_the_sure_one(store):
    assert _callers(store, DISK)[DIRECT, DISK] == (1.0, None)


def test_the_interface_keeps_its_own_callers_and_what_fits_it(store):
    fitting = {(DISK, LOAD): (0.5, None), (TAPE, LOAD): (0.5, None)}
    calls = {(NAMED, LOAD): (0.8, None), (GIVEN, LOAD): (0.8, None), (DIRECT, LOAD): (0.8, None)}
    assert _callers(store, LOAD) == calls | fitting


def test_what_fits_an_interface_depends_on_each_place_that_asks_for_it(store):
    assert _callers(store, AGAIN) == {(IN_PLACE, AGAIN): (0.8, None), (DISK, AGAIN): (0.5, None), (TAPE, AGAIN): (0.5, None)}


def test_the_two_links_are_one_step(store):
    near = {s["id"]: s for tier in _batch_bfs(store, TAPE, 1).values() for s in tier}
    assert set(near) == {NAMED, GIVEN, DIRECT, IN_PLACE} and near[NAMED]["through"] == LOAD
    assert {s["id"]: s["depth"] for tier in _batch_bfs(store, TAPE, 2).values() for s in tier}[MAIN] == 2


def test_no_call_through_an_interface_is_a_direct_use(store):
    tiers = {s["id"]: tier for tier, rows in _batch_bfs(store, DISK, 3).items() for s in rows}
    assert tiers.pop(DIRECT) == "USE IT DIRECTLY"
    assert set(tiers.values()) == {"LIKELY AFFECTED"}


def test_a_caller_may_run_each_method_that_fits(store):
    assert {c["id"]: c["confidence"] for c in callees_by_depth(store, NAMED, 1)} == {LOAD: 0.8, DISK: MAY_RUN, TAPE: MAY_RUN}
    assert {c["id"]: c["confidence"] for c in callees_by_depth(store, IN_PLACE, 1)} == {AGAIN: 0.8, DISK: MAY_RUN, TAPE: MAY_RUN}
    assert {c["id"]: c["confidence"] for c in callees_by_depth(store, OUTSIDE, 1)} == {LOG: MAY_RUN}


def test_the_answers_name_the_interface(store):
    assert "through Store.Load" in format_impact(TAPE, store, 3, "", include=["all"])
    told = format_impact_answer(TAPE, store)
    assert "affects 5 symbols in 2 files, 5 of them only possible, and" in told and "through Store.Load, possible)" in told
    assert re.search(r"- `main`:\d+ -- likely affected \(2 hops via `Named` \[a.go:\d+\], possible\)", told)
    assert "`Direct`" in (told := format_impact_answer(DISK, store)) and "direct caller, possible" not in told.partition("`Direct`")[2][:60]
    assert "Callers of" in (text := format_callers(TAPE, store)) and "possible, through Store.Load" in text
    assert ": 3, 3 of them only may call it\n" in text


def test_an_answer_cut_at_the_limit_says_that_callers_are_beyond(store):
    assert "Users farther away than 1 step are left out, as asked." in format_impact_answer(TAPE, store, 1)


def test_the_command_line_names_and_counts_them(db):
    found = callers_data(db, TAPE)
    assert {c["id"]: c["through"] for c in found["callers"]} == {NAMED: LOAD, DIRECT: LOAD, IN_PLACE: AGAIN}
    assert found["count"] == 3 and {r["id"] for r in found["references"]} == {GIVEN}
    assert impact_data(db, TAPE)["counts"]["likely_affected"] == 5


def test_a_caller_counts_once(db):
    assert caller_counts(db, [DISK, TAPE, LOG, LOAD, MAIN]) == {DISK: 3, TAPE: 3, LOG: 2, LOAD: 2}


@pytest.mark.parametrize("part", ["Loa", "rit"])
def test_a_part_of_a_name_counts_the_same_callers(db, part):
    found = {d["id"]: d["callers"] for d in where_data(db, part)["definitions"]}
    assert found == {i: caller_counts(db, [i]).get(i, 0) for i in found} and max(found.values()) == {"Loa": 3, "rit": 2}[part]


def test_what_a_call_may_run_is_told_from_what_it_calls(store):
    told = format_callees(NAMED, store, 1)
    assert "`Named` [a.go:8] calls 1 symbol and may run 2 more within 1 calls" in told
    assert [line for line in told.splitlines() if line.startswith("- ")] == [
        "- depth 1: `Store.Load` a.go:2",
        "- depth 1: `Disk.Load` a.go:3 (possible, through Store.Load)",
        "- depth 1: `Tape.Load` a.go:4 (possible, through Store.Load)",
    ]
    assert "- depth 1: `Disk.Load` a.go:3\n" in format_callees(DIRECT, store, 1) + "\n"  # it calls this one by name, too
    callees = {c["id"]: c.get("through") for c in impact._batch_callees(store, DIRECT)}
    assert callees == {DISK: None, LOAD: None, TAPE: LOAD}
    assert "Load [a.go:4] (confidence: 0.60, possible, through Store.Load)" in format_impact(DIRECT, store, 1, "", include=["all"])


def test_what_only_a_possible_callee_calls_is_only_possible(tmp_path):
    graph = _graph()
    for name in ("spin", "turn"):
        graph.add_node(Node(f"d.go:{name}:Function", name, NodeKind.FUNCTION, "d.go", start_line=1))
        graph.add_edge(Edge(DISK, f"d.go:{name}:Function", EdgeType.CALLS, 0.9))
    graph.add_edge(Edge(LOAD, "d.go:turn:Function", EdgeType.CALLS, 0.9))
    with GraphStore(tmp_path / "graph.db") as adapter:
        adapter.init_db()
        adapter.bulk_load(graph)
        found = {c["name"]: c["possible"] for c in callees_by_depth(adapter, NAMED, 2) if c["depth"] == 2}
        told = format_callees(NAMED, adapter, 2)
    assert found == {"spin": True, "turn": False}
    assert "- depth 2: `spin` d.go:1 (possible)" in told and "- depth 2: `turn` d.go:1\n" in told + "\n"


def test_the_page_of_a_symbol_counts_who_may_run_it(store):
    page = format_context(TAPE, store, "", include=["all"])
    callers = page.partition("## Callers")[2].partition("## Callees")[0]
    assert callers.startswith(" (3)")
    assert "- Named [a.go:8] (possible, through Store.Load)" in callers and "- InPlace [b.go:" in callers
    page = format_context(DIRECT, store, "", include=["all"]).partition("## Callees")[2]
    assert page.startswith(" (3)") and page.count("(possible, through") == 1 and "- Tape.Load [a.go:4] (possible" in page


def test_the_terminal_names_the_interface(db, capsys):
    render_callers(Out(color=False), callers_data(db, TAPE), 10)
    render_impact(Out(color=False), impact_data(db, DIRECT), 10)
    told = capsys.readouterr().out
    assert "CALLS, through Store.Load" in told and "Load (possible, through Store.Load)" in told


def test_many_symbols_at_once_answer_as_each_alone(store):
    several = [DISK, TAPE, LOG, LOAD]
    assert batch_bfs_each(store, several, 3) == {each: _batch_bfs(store, each, 3) for each in several}


def test_a_path_goes_through_the_interface_in_one_step(db):
    result = trace(db, MAIN, TAPE)
    assert [(h.node.id, h.via, h.through) for h in result.paths[0].hops] == [
        (MAIN, None, None),
        (NAMED, "CALLS", None),
        (TAPE, "interface", LOAD),
    ]
    assert "as Store.Load, may run this one" in format_trace(result)
    assert find_paths(db, {OUTSIDE}, {LOG}, max_hops=1)[0][0][0] == [OUTSIDE, LOG]


@pytest.mark.parametrize(("first", "later"), [(LOAD, AGAIN), (AGAIN, LOAD)])
def test_of_equally_sure_calls_a_path_names_the_first_in_the_file(tmp_path, first, later):
    graph = _graph()
    twice = "c.go:Twice:Function"
    graph.add_node(Node(twice, "Twice", NodeKind.FUNCTION, "c.go", start_line=1))
    for asked, line in ((first, 3), (later, 9)):
        graph.add_edge(Edge(twice, asked, EdgeType.CALLS, 0.8, {"call_line": line}))
    with GraphStore(tmp_path / "graph.db") as adapter:
        adapter.init_db()
        adapter.bulk_load(graph)
        paths, _, _ = find_paths(adapter, {twice}, {DISK})
    (step,) = paths[0][1]
    assert (step.type, step.call_line, step.through) == ("interface", 3, first)


def test_test_selection_reads_the_same_links_from_a_graph_in_memory(db):
    ids, kinds = [DISK, TAPE, LOG, LOAD], {}
    views = StoreView(db), MemoryView(_graph())
    direct = [set(view.reverse_edges(ids, ("CALLS",), kinds)) for view in views]
    assert direct[0] == direct[1] and not any(info.through for _, _, info in direct[0])
    (steps, run), (in_memory, run_in_memory) = (view.calls_through(ids, kinds) for view in views)
    assert (set(steps), run) == (set(in_memory), run_in_memory)
    assert run == {LOAD: [DISK, TAPE], WRITE: [LOG]}
    assert {(src, g, info.through) for src, g, info in steps} == {
        (NAMED, LOAD, LOAD),
        (DIRECT, LOAD, LOAD),
        (IN_PLACE, LOAD, AGAIN),
        (OUTSIDE, WRITE, WRITE),
        (EITHER, WRITE, WRITE),
    }


def test_a_stored_answer_is_the_live_one(db, tmp_path):
    save_hubs(_graph(), tmp_path)
    hubs, _ = load_hubs(tmp_path)
    assert DISK not in hubs or hubs[DISK] == _batch_bfs(db, DISK)
    assert hubs[LOAD] == _batch_bfs(db, LOAD)


def test_an_implements_link_without_the_mark_is_only_what_it_says(tmp_path):
    with GraphStore(tmp_path / "graph.db") as adapter:
        adapter.init_db()
        adapter.bulk_load(_graph(marks={}))
        assert _callers(adapter, TAPE) == {} == _callers(ServingGraph(adapter), TAPE)
        assert set(node_infos(adapter, [TAPE])) == {TAPE}


def test_many_calls_and_many_types_cost_one_query_each(db, monkeypatch):
    asked: list[str] = []
    query = GraphStore.query
    monkeypatch.setattr(GraphStore, "query", lambda self, text, *rest: asked.append(text) or query(self, text, *rest))
    _batch_query_callers(db, [TAPE])
    several = len(asked)
    _batch_query_callers(db, [TAPE, DISK, LOG, NAMED])
    assert len(asked) == 2 * several


MANY = 60
CHECK = "a.go:Checker.Check:Method"


def _fits(i: int) -> str:
    return f"t.go:T{i}.Check:Method"


@pytest.fixture(scope="module")
def generated() -> KnowledgeGraph:
    """In generated code thousands of functions call `v.(interface{ Check() error }).Check()`, each in a place of its own, and
    thousands of types have that method. Here each of these calls the next, so all are in one step of a search."""
    graph = KnowledgeGraph()
    graph.add_node(Node(CHECK, "Check", NodeKind.METHOD, "a.go", start_line=1, metadata={"dispatches": CHECK}))
    for i in range(MANY):
        place = f"p{i}.go:interface#1.Check:Method"
        graph.add_node(Node(place, "Check", NodeKind.METHOD, f"p{i}.go", start_line=1, metadata={"dispatches": CHECK}))
        graph.add_node(Node(_fits(i), "Check", NodeKind.METHOD, "t.go", start_line=i + 1))
        graph.add_edge(Edge(place, CHECK, EdgeType.IMPLEMENTS, 0.5))
        graph.add_edge(Edge(_fits(i), CHECK, EdgeType.IMPLEMENTS, 0.5))
        graph.add_edge(Edge(_fits(i), place, EdgeType.CALLS, 0.8))
    return graph


@pytest.fixture(scope="module")
def generated_db(generated, tmp_path_factory) -> Iterator[GraphStore]:
    with GraphStore(tmp_path_factory.mktemp("generated") / "graph.db") as adapter:
        adapter.init_db()
        adapter.bulk_load(generated)
        yield adapter


def test_impact_makes_no_row_for_each_caller_of_each_method(generated, generated_db, tmp_path, monkeypatch):
    rows = []
    monkeypatch.setattr(impact, "_edge_order", lambda row, order=impact._edge_order: rows.append(row) or order(row))
    monkeypatch.setattr(impact, "callee_rows", lambda *a, ask=impact.callee_rows: rows.extend(found := ask(*a)) or found)
    save_hubs(generated, tmp_path)
    for adapter in (generated_db, ServingGraph(generated_db)):
        assert sum(map(len, _batch_bfs(adapter, _fits(0), 3).values())) == MANY - 1
        assert len(impact.callees_by_depth(adapter, _fits(0), 3)) == 2 * MANY - 1  # the places, and what fits but itself
    walks = 2 + len(load_hubs(tmp_path)[0])
    assert len(rows) < 3 * walks * 4 * MANY  # three steps, each link a few times: not MANY * MANY


def test_searches_make_no_step_for_each_caller_of_each_method(generated, generated_db, monkeypatch):
    steps = []
    monkeypatch.setattr(trace_module, "EdgeInfo", lambda *a, make=trace_module.EdgeInfo, **kwargs: steps.append(a) or make(*a, **kwargs))
    for view in (StoreView(generated_db), MemoryView(generated)):
        assert set(dependents(view, {_fits(0)}, 3)) == {_fits(i) for i in range(1, MANY)}
    paths, _, _ = find_paths(generated_db, {_fits(1)}, {_fits(2)}, max_paths=3)
    assert paths[0][0] == [_fits(1), _fits(2)] and len(paths) == 3
    assert find_paths(generated_db, {_fits(1)}, {CHECK.replace("Check", "Gone")})[0] == []  # looks at all there is
    assert len(steps) < 4 * 6 * 4 * MANY  # four searches of at most six steps, each link a few times


def test_a_repository_of_a_workspace_keeps_its_interfaces():
    workspace = WorkspaceGraph()
    for name in ("one", "two"):
        workspace.add(RepoGraph(name, f"{name}/", _graph(), SymbolTable()))
    fits = HeldFits.of(workspace.graph)
    assert may_run([f"one/{LOAD}", f"two/{AGAIN}"], fits)[0] == {
        f"one/{LOAD}": [f"one/{DISK}", f"one/{TAPE}"],
        f"two/{AGAIN}": [f"two/{DISK}", f"two/{TAPE}"],
    }
    assert called_through([f"two/{TAPE}"], fits) == {f"two/{LOAD}": [f"two/{TAPE}"], f"two/{AGAIN}": [f"two/{TAPE}"]}
    assert may_run([WRITE], fits)[0] == {WRITE: [f"one/{LOG}", f"two/{LOG}"]}  # an interface outside is one for all


# One type fits and nobody outside can write another (``Vault``); one fits, but others may be written elsewhere (``Port``); and
# two fit, of which each link says that it is the only one (``Pair``).
KEEP, SHIP, SEND = "s.go:Vault.keep:Method", "s.go:Port.Ship:Method", "s.go:Pair.send:Method"
BOX, BOAT, FAX, WIRE = "s.go:Box.keep:Method", "s.go:Boat.Ship:Method", "s.go:Fax.send:Method", "s.go:Wire.send:Method"
# A Rust trait: the link of its one known impl is sure, for a changed trait breaks it, and yet others can fit.
FLAG, THREADS = "s.rs:Flag.name:Method", "s.rs:Threads.name:Method"
SURE_LINKS = [
    (BOX, KEEP, EdgeType.IMPLEMENTS, 1.0),
    (BOAT, SHIP, EdgeType.IMPLEMENTS, 0.6),
    (FAX, SEND, EdgeType.IMPLEMENTS, 1.0),
    (WIRE, SEND, EdgeType.IMPLEMENTS, 1.0),
    (THREADS, FLAG, EdgeType.IMPLEMENTS, 1.0),
    ("s.rs:list:Function", FLAG, EdgeType.CALLS, 1.0),
    ("s.go:Close:Function", KEEP, EdgeType.CALLS, 1.0),
    ("s.go:Guess:Function", KEEP, EdgeType.CALLS, 0.5),
    ("s.go:Sail:Function", SHIP, EdgeType.CALLS, 1.0),
    ("s.go:Call:Function", SEND, EdgeType.CALLS, 1.0),
    ("s.go:main:Function", "s.go:Close:Function", EdgeType.CALLS, 1.0),
]


def _sure_graph() -> KnowledgeGraph:
    graph = KnowledgeGraph()
    for line, node_id in enumerate(dict.fromkeys(i for link in SURE_LINKS for i in link[:2]), 1):
        path, name, kind = node_id.split(":")
        mark = (
            {"dispatches": node_id}
            if node_id in (KEEP, SHIP, SEND)
            else {"dispatches": node_id, "dispatches_open": True}
            if node_id == FLAG
            else None
        )
        graph.add_node(Node(node_id, name.rsplit(".", 1)[-1], NodeKind(kind), path, start_line=line, metadata=mark))
    for link in SURE_LINKS:
        graph.add_edge(Edge(*link))
    return graph


@pytest.fixture(scope="module")
def sure_db(tmp_path_factory: pytest.TempPathFactory) -> Iterator[GraphStore]:
    with GraphStore(tmp_path_factory.mktemp("sure") / "graph.db") as adapter:
        adapter.init_db()
        adapter.bulk_load(_sure_graph())
        yield adapter


@pytest.fixture(params=["database", "server"])
def sure(sure_db: GraphStore, request: pytest.FixtureRequest) -> GraphStore | ServingGraph:
    return sure_db if request.param == "database" else ServingGraph(sure_db)


def test_a_method_that_is_replaced_itself_still_runs(tmp_path: Path) -> None:
    """``class Late extends Send``, ``class Send implements Job``, each with the method: a call of the interface's runs either."""
    job, send, late = (f"a.ts:{name}.run:Method" for name in ("Job", "Send", "Late"))
    graph = KnowledgeGraph()
    for line, node_id in enumerate((job, send, late), 1):
        mark = {"dispatches": node_id} if node_id != late else None
        graph.add_node(Node(node_id, "run", NodeKind.METHOD, "a.ts", start_line=line, metadata=mark))
    for link in ((send, job), (late, job), (late, send)):
        graph.add_edge(Edge(*link, EdgeType.IMPLEMENTS, 0.9))
    with GraphStore(tmp_path / "graph.db") as db:
        db.init_db()
        db.bulk_load(graph)
        for fits in (StoredFits(db), HeldFits.of(graph)):
            run, sure = may_run([job, send, late], fits)
            assert {method: sorted(found) for method, found in run.items()} == {job: [late, send], send: [late]}
            assert set(sure.values()) == {MAY_RUN}
            assert called_through([send], fits) == {job: [send]}


def test_the_only_one_that_can_fit_is_run_for_sure(sure):
    assert _callers(sure, BOX) == {("s.go:Close:Function", BOX): (1.0, KEEP), ("s.go:Guess:Function", BOX): (0.5, KEEP)}
    tiers = {s["id"]: tier for tier, rows in _batch_bfs(sure, BOX, 2).items() for s in rows}
    assert tiers["s.go:Close:Function"] == "USE IT DIRECTLY"
    assert "through Vault.keep" in format_callers(BOX, sure)
    assert [line for line in format_callers(BOX, sure).splitlines() if "Close" in line and "possible" in line] == []


@pytest.mark.parametrize(
    ("method", "caller"),
    [(BOAT, "s.go:Sail:Function"), (FAX, "s.go:Call:Function"), (WIRE, "s.go:Call:Function"), (THREADS, "s.rs:list:Function")],
)
def test_one_that_need_not_be_the_only_one_is_possible(sure, method, caller):
    assert [found[0] for (who, _), found in _callers(sure, method).items() if who == caller] == [MAY_RUN]
    assert "(possible, through " in format_callers(method, sure)


def test_a_changed_trait_breaks_its_one_impl_for_sure(sure):
    assert _callers(sure, FLAG)[THREADS, FLAG] == (1.0, None)


def test_each_store_of_one_graph_is_as_sure(sure_db):
    marked = [FLAG, KEEP, SHIP, SEND]
    stores = {"database": StoredFits(sure_db), "server": ServingGraph(sure_db).fits, "memory": HeldFits.of(_sure_graph())}
    for name, fits in stores.items():
        run, sure = may_run(marked, fits)
        assert run == {FLAG: [THREADS], KEEP: [BOX], SHIP: [BOAT], SEND: [FAX, WIRE]}, name
        assert sure == {FLAG: MAY_RUN, KEEP: 1.0, SHIP: MAY_RUN, SEND: MAY_RUN}, name


def test_what_a_call_runs_for_sure_is_a_callee(sure):
    callees = {c["id"]: c for c in callees_by_depth(sure, "s.go:main:Function", 3)}
    assert callees[BOX]["possible"] is False and callees[BOX]["confidence"] == 1.0
    assert {c["id"]: c["possible"] for c in callees_by_depth(sure, "s.go:Call:Function", 1)} == {SEND: False, FAX: True, WIRE: True}
    page = format_context("s.go:Close:Function", sure, "", include=["all"])
    assert "Box.keep" in page and "possible" not in page


def test_a_path_through_the_only_one_is_sure(sure_db):
    for source, target, confidence in (("Close", BOX, 1.0), ("Sail", BOAT, MAY_RUN), ("Call", FAX, MAY_RUN)):
        paths, _, _ = find_paths(sure_db, {f"s.go:{source}:Function"}, {target})
        assert [edge.confidence for edge in paths[0][1]] == [confidence]
    for view in (StoreView(sure_db), MemoryView(_sure_graph())):
        links, _run = view.calls_through([BOX], {})
        assert sorted(info.confidence for _, _, info in links) == [0.5, 1.0]
