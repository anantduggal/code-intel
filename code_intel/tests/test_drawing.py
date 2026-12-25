"""What the explorer draws of a project, a part of it or one function (code_intel/explorer/drawing.py and project.py)."""

from __future__ import annotations

import random
import subprocess
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

import pytest

from code_intel.cli_graph.queries import dead_data, impact_data
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import GraphStore
from code_intel.explorer import drawing
from code_intel.explorer.app import trace_payload
from code_intel.explorer.changes import changes_payload
from code_intel.explorer.drawing import MOST_ROWS, ROOM, draw, in_order
from code_intel.explorer.project import Project, find
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.serving import ServingGraph, serving_graph
from code_intel.mcp.tools.impact_answer import UNSEEN
from code_intel.models import Edge, Node
from code_intel.tests.graph_fixture import build_graph

CALLS = EdgeType.CALLS


def _graph(
    files: dict[str, str],
    links: Sequence[tuple[str, str, EdgeType] | tuple[str, str, EdgeType, float]] = (),
    groups: Sequence[str] = (),
    dead: str = "",
) -> KnowledgeGraph:
    """Files with the functions they define, links between functions, communities and dead ones, all by name."""
    g = KnowledgeGraph()
    ids = {name: f"{path}:{name}:Function" for path, names in files.items() for name in names.split()}
    for path, names in files.items():
        g.add_node(Node(id=f"{path}:{Path(path).name}:File", name=Path(path).name, kind=NodeKind.FILE, file_path=path))
        for line, name in enumerate(names.split(), 1):
            said = {"dead_status": "dead", "dead_reason": "zero callers", "dead_detail": "confirmed"} if name in dead.split() else {}
            test = "tests/" in path
            g.add_node(
                Node(
                    id=ids[name],
                    name=name,
                    kind=NodeKind.FUNCTION,
                    file_path=path,
                    start_line=line,
                    end_line=line,
                    is_test=test,
                    metadata=said,
                )
            )
    for a, b, kind, *sure in links:
        g.add_edge(Edge(source_id=ids.get(a, a), target_id=ids.get(b, b), type=kind, confidence=sure[0] if sure else 1.0, metadata={}))
    for number, members in enumerate(groups):
        group = f"community:{number}:Community"
        g.add_node(
            Node(
                id=group, name=f"group {number}", kind=NodeKind.COMMUNITY, file_path="", metadata={"top_symbols": str(members.split()[:2])}
            )
        )
        for name in members.split():
            g.add_edge(Edge(source_id=ids[name], target_id=group, type=EdgeType.MEMBER_OF, confidence=1.0, metadata={}))
    return g


@contextmanager
def _project(tmp_path: Path, graph: KnowledgeGraph) -> Iterator[Project]:
    (tmp_path / ".code-intel").mkdir()
    adapter = GraphStore(tmp_path / ".code-intel" / "graph.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    try:
        yield Project(adapter, tmp_path, tmp_path / ".code-intel")
    finally:
        adapter.close()


def _labels(drawing: dict) -> list[str]:
    return [row["label"] for row in drawing["rows"]]


def _links(drawing: dict, which: str = "links") -> set[tuple[str, str]]:
    rows = _labels(drawing)
    return {(rows[a], rows[b]) for a, b, _ in drawing[which]}


SHOP = {"shop.py": "price total receipt spare", "tests/test_shop.py": "test_total"}
SHOP_LINKS = [("total", "price", CALLS), ("receipt", "total", CALLS), ("test_total", "total", CALLS)]


def test_a_small_project_is_drawn_function_by_function(tmp_path: Path) -> None:
    (tmp_path / "shop.py").write_text("def price(): ...\ndef total(): return price()\ndef receipt(): return total()\ndef spare(): ...\n")
    with _project(tmp_path, _graph(SHOP, SHOP_LINKS)) as project:
        seen = draw(project, {}, {})
    assert seen["level"] == "function"
    assert [name for name in _labels(seen) if name != "spare"] == ["receipt", "total", "price"]  # users above what they use
    assert _links(seen) == {("receipt", "total"), ("total", "price")}
    assert seen["mark"]["subject"]["name"] in ("price", "total")
    assert seen["tests"] == {"count": 1, "files": 1}
    assert dict(zip(_labels(seen), [row["code"] for row in seen["rows"]], strict=True))["total"] == ["def total(): return price()"]


@pytest.mark.parametrize("sizes", [(290, 3, 2), (30, 30), (4, 5, 6, 7, 8)], ids=["one large", "two equal", "five small"])
def test_the_room_that_files_leave_goes_to_their_functions(tmp_path: Path, sizes: tuple[int, ...]) -> None:
    """In each file the first function uses the most and the last is the most used."""
    files = {f"m{k}.py": " ".join(f"f{k}_{i}" for i in range(n)) for k, n in enumerate(sizes)}
    links = [(f"f{k}_0", f"f{k}_{i}", CALLS) for k, n in enumerate(sizes) for i in range(1, n)]
    links += [(f"f{k}_{i}", f"f{k}_{n - 1}", CALLS) for k, n in enumerate(sizes) for i in range(1, n - 1)]
    with _project(tmp_path, _graph(files, links)) as project:
        seen = draw(project, {}, {})
        rests = [row for row in seen["rows"] if "at" not in row["open"]]
        behind = [draw(project, row["open"], {}) for row in rests]
    named = {row["open"]["at"] for row in seen["rows"] if "at" in row["open"]}
    opened = [k for k, n in enumerate(sizes) if n == max(sizes)]
    assert {f"m{k}.py:f{k}_{i}:Function" for k in opened for i in (0, sizes[k] - 1)} <= named
    assert len(seen["rows"]) == ROOM
    assert seen["base"]["by"] == max(sizes) - 1  # so many functions use the most used one, whatever has a row
    assert {row["open"]["in"] for row in rests} == set(files)
    assert len(named) + sum(row["size"] for row in rests) == sum(sizes)
    whole = [sizes[int(row["open"]["in"][1:-3])] for row in rests]
    assert [len(page["rows"]) for page in behind] == whole  # a file's own page has them all


def test_a_file_keeps_its_row_beside_its_functions(tmp_path: Path) -> None:
    """Imports lead from file to file, and code outside of functions has no other place."""
    files = {f"m{k}.py": f"f{k} g{k}" for k in range(9)}
    links = [("m1.py:m1.py:File", "m0.py:m0.py:File", EdgeType.IMPORTS), *((f"{path}:{path}:File", "f0", CALLS) for path in files)]
    links += [("g1", "f0", CALLS), ("g2", "f0", CALLS), ("m3.py:m3.py:File", "g3", CALLS)]
    with _project(tmp_path, _graph(files, links)) as project:
        seen, dead = draw(project, {}, {"break": "m0.py:f0:Function"}), draw(project, {}, {"dead": ""})
    place = [row["open"].get("in") for row in seen["rows"]]
    assert set(files) < set(place) and len(place) == ROOM
    assert (place.index("m1.py"), place.index("m0.py")) in {(a, b) for a, b, _ in seen["links"]}
    assert seen["mark"]["count"] == sum(row["hits"] for row in seen["rows"]) == 11
    # Whatever the question marks: so many functions use it, and the same ones have a row
    assert seen["base"] == dead["base"] == {"name": "f0", "by": 2}
    assert set(_labels(seen)) == set(_labels(dead))


def test_what_can_break_is_the_impact_tools_answer(tmp_path: Path) -> None:
    with _project(tmp_path, _graph(SHOP, SHOP_LINKS)) as project:
        seen = draw(project, {}, {"break": "shop.py:price:Function"}, names=1)
        said = [d["id"] for tier in impact_data(project.store, "shop.py:price:Function")["tiers"].values() for d in tier]
    mark = seen["mark"]
    assert (
        {name["id"] for name in mark["names"]}
        == set(said)
        == {"shop.py:total:Function", "shop.py:receipt:Function", "tests/test_shop.py:test_total:Function"}
    )
    assert (mark["count"], mark["direct"], mark["in_tests"], mark["test_files"], mark["elsewhere"]) == (2, 1, 1, 1, 0)
    assert _links(seen, "red") == {("total", "price")}
    assert {row["label"]: row["hits"] for row in seen["rows"]} == {"receipt": 1, "total": 1, "price": 0, "spare": 0}


def test_every_place_leads_to_every_function(tmp_path: Path) -> None:
    """Whoever clicks row after row comes to each definition, tests too, and no row is the whole of what it stands in."""
    rng = random.Random(3)
    files = {f"{'/'.join(rng.choice('abcdefgh') for _ in range(rng.randint(0, 5)))}/m{i}.py".lstrip("/"): f"f{i} g{i}" for i in range(400)}
    files |= {f"flat/n{i}.py": f"h{i}" for i in range(MOST_ROWS + 50)} | {"a/tests/test_a.py": "test_a test_b"}
    files["generated/api.py"] = " ".join(f"k{i}" for i in range(2 * MOST_ROWS + 50))

    been = set[str]()

    def reach(scope: dict[str, str]) -> set[str]:
        if (key := str(sorted(scope.items()))) in been:
            return set()
        been.add(key)
        seen = draw(project, scope, {})
        assert 1 < len(seen["rows"]) <= (MOST_ROWS + 2 if scope else ROOM) or seen["level"] == "function", scope
        own = {row["label"] for row in seen["rows"] if "at" in row["open"]}
        return own.union(*(reach(row["open"]) for row in seen["rows"] if "at" not in row["open"]))

    with _project(tmp_path, _graph(files)) as project:
        found = reach({}) | reach({"tests": "1"})
    assert found == {name for names in files.values() for name in names.split()}


def test_one_function_stands_between_what_uses_it_and_what_it_uses(tmp_path: Path) -> None:
    (tmp_path / "shop.py").write_text("def price(): ...\ndef total(): return price()\ndef receipt(): return total()\ndef spare(): ...\n")
    with _project(tmp_path, _graph(SHOP, [*SHOP_LINKS, ("spare", "total", EdgeType.REFERENCES)], ["price total receipt"])) as project:
        seen = draw(project, {"at": "shop.py:total:Function"}, {})
    assert _labels(seen) == ["receipt", "spare", "total", "price"]
    assert [row["names"][0]["why"] for row in seen["rows"][:2]] == ["calls it", "refers to it"]
    assert seen["rows"][0]["code"] == ["def receipt(): return total()"]
    assert seen["rows"][3]["via"] == "calls it"
    assert _links(seen, "red") == {("receipt", "total"), ("spare", "total")}
    assert (seen["one"]["users"], seen["one"]["uses"], seen["one"]["group"]["name"]) == (2, 1, "group 0")
    assert (seen["mark"]["count"], seen["mark"]["in_tests"]) == (2, 1)


def test_groups_hold_all_functions_and_open(tmp_path: Path) -> None:
    files = {"a.py": "a b c", "b.py": "d e f g", "c.py": "x y"}
    with _project(tmp_path, _graph(files, [("a", "d", CALLS)], ["a b c", "d e f g", "x y"])) as project:
        seen = draw(project, {"by": "group"}, {})
        opened = {name for row in seen["rows"] for name in _labels(draw(project, row["open"], {}))}
    assert {row["label"]: row["size"] for row in seen["rows"]} == {"group 0": 3, "group 1": 4, "in no group": 2}
    assert {row["label"]: row["sub"] for row in seen["rows"]}["group 1"] == "d, e"
    assert opened == set("abcdefgxy")


def test_a_graph_without_a_definition_is_no_drawing_but_says_why(tmp_path: Path) -> None:
    with _project(tmp_path, KnowledgeGraph()) as project:
        seen = draw(project, {}, {})
    assert seen["rows"] == [] and seen["mark"] is None
    assert seen["looked_at"]["files"] == 0


def test_a_name_a_file_and_a_folder_are_found(tmp_path: Path) -> None:
    with _project(tmp_path, _graph({"pay/card.py": "charge_card", "pay/cash.py": "count_cash"})) as project:
        assert find(project, None, "card") == [
            {"name": "charge_card", "kind": "function", "where": "pay/card.py, line 1", "at": "pay/card.py:charge_card:Function"},
            {"name": "pay/card.py", "kind": "file", "where": "", "in": "pay/card.py"},
        ]
        assert [found["in"] for found in find(project, None, "pay")] == ["pay/"]


def test_users_stand_above_what_they_use_wherever_that_can_be() -> None:
    rng = random.Random(1)
    for count in (2, 9, 17, 60):
        place = list(range(count))
        rng.shuffle(place)
        links = Counter({(place[a], place[b]): rng.randint(1, 9) for a in range(count) for b in range(a + 1, count) if rng.random() < 0.3})
        order = in_order(count, links)
        assert sorted(order) == list(range(count))
        at = {row: k for k, row in enumerate(order)}
        assert all(at[a] < at[b] for a, b in links)
    circle = Counter({(0, 1): 5, (1, 2): 5, (2, 0): 1})
    assert in_order(3, circle) == [0, 1, 2]  # the weakest link leads up


def test_a_constant_is_no_row_but_can_be_found_and_opened(tmp_path: Path) -> None:
    graph = _graph({"shop.py": "total"})
    limit = Node(id="shop.py:LIMIT:Constant", name="LIMIT", kind=NodeKind.CONSTANT, file_path="shop.py", start_line=1, end_line=1)
    graph.add_node(limit)
    graph.add_edge(Edge(source_id="shop.py:total:Function", target_id=limit.id, type=EdgeType.REFERENCES, confidence=1.0, metadata={}))
    with _project(tmp_path, graph) as project:
        assert _labels(draw(project, {}, {})) == ["total"]
        [found] = find(project, None, "limit")
        assert _labels(draw(project, {"at": found["at"]}, {})) == ["total", "LIMIT"]


def _with_a_value(
    kind: str, named: str, at: int, touches: Sequence[tuple[str, EdgeType, list[int], list[tuple[int, str]]]]
) -> KnowledgeGraph:
    """Thirteen functions whose names end in "total", a class with a method, and a field or a constant that some of them read and set."""
    graph = _graph({"till.go": " ".join(f"f{n}_total" for n in range(13))})
    for name, what, line in (("Till", NodeKind.CLASS, 20), ("Till.add", NodeKind.METHOD, 24), ("setMode", NodeKind.FUNCTION, 30)):
        graph.add_node(Node(f"till.go:{name}:{what}", name.rpartition(".")[2], what, "till.go", line, line + 5))
    value = f"till.go:{named}:{kind}"
    graph.add_node(Node(value, named.rpartition(".")[2], NodeKind(kind), "till.go", at, at))
    for user, how, lines, values in touches:
        graph.add_edge(
            Edge(
                f"till.go:{user}",
                value,
                how,
                1.0,
                {"lines": lines, "source_line": lines[0], **({"values": [list(v) for v in values]} if values else {})},
            )
        )
    return graph


def test_a_field_is_found_behind_the_functions_and_its_page_says_who_reads_and_who_sets_it(tmp_path: Path) -> None:
    read, sets = EdgeType.READS, EdgeType.WRITES
    touches = [
        ("Till.add:Method", read, [25], []),
        ("Till.add:Method", sets, [25], [(25, "t.total += n")]),
        ("setMode:Function", sets, [31, 33, 34], [(31, "0"), (33, "1")]),
        ("f0_total:Function", read, [1, 2], []),
    ]
    (tmp_path / "with").mkdir()
    with _project(tmp_path / "with", _with_a_value("Field", "Till.total", 21, touches)) as project:
        found = [each["name"] for each in find(project, None, "total")]
        whole, page = find(project, None, "till.total"), draw(project, {"at": "till.go:Till.total:Field"}, {})
        drawn, field = draw(project, {}, {}), "till.go:Till.total:Field"
        [way] = trace_payload(project.store, {"source": "till.go:setMode:Function", "target": field})["paths"]
        back = trace_payload(project.store, {"source": field, "target": "till.go:setMode:Function"})
    assert [step["how"] for step in way["steps"]] == ["", "sets it in lines 31, 33, 34"] and not back["paths"] and back["reverse"]
    assert found == [*sorted((f"f{n}_total" for n in range(13)), key=lambda name: (len(name), name))[:12], "Till.total"]
    assert whole[0] == {"name": "Till.total", "kind": "field", "where": "till.go, line 21", "at": "till.go:Till.total:Field"}
    assert {row["label"]: (row["sub"], row["names"][0]["why"]) for row in page["rows"] if row["names"]} == {
        "f0_total": ("till.go, line 1", "reads it in lines 1, 2"),
        "Till.add": ("till.go, line 25", "sets it in line 25: t.total += n; reads it in line 25"),
        "setMode": ("till.go, line 31", "sets it in line 31: 0; in line 33: 1; in line 34"),
    }
    assert page["one"]["kind"] == "Field" and page["one"]["users"] == 3
    without = _with_a_value("Field", "Till.total", 21, [])
    without.remove_nodes({"till.go:Till.total:Field"})
    (tmp_path / "without").mkdir()
    with _project(tmp_path / "without", without) as project:
        assert draw(project, {}, {}) == drawn


def test_the_page_of_a_python_field_marks_them_too(tmp_path: Path) -> None:
    till = "class Price:\n    amount: int = 0\n\n\nclass Cost:\n    amount: int = 0\n"
    code = """from till import Cost, Price

def read(p: Price, either: Price | Cost):
    a = p.amount
    return [a, either.amount]

def put(p: Price, either: Price | Cost):
    p.amount = 1
    either.amount = 2

def twice(p: Price, either: Price | Cost):
    return [p.amount, either.amount]
"""
    with _project(tmp_path, build_graph(tmp_path / "code", {"till.py": till, "use.py": code})) as project:
        page = draw(project, {"at": "till.py:Price.amount:Field"}, {})
    assert {row["label"]: row["names"][0]["why"] for row in page["rows"] if row["names"]} == {
        "read": "reads it in lines 4, 5 (uncertain)",
        "put": "sets it in line 8: 1; in line 9 (uncertain): 2",
        "twice": "reads it in line 12",
    }


def test_the_page_of_a_field_marks_the_lines_where_it_is_only_possibly_used(tmp_path: Path) -> None:
    code = """import type { Cost, Price } from "./till"
export function read(p: Price, either: Price | Cost) { const a = p.amount
  return [a, either.amount] }
export function set(p: Price, either: Price | Cost) { p.amount = 1
  either.amount = 2 }
export function may(either: Price | Cost) { return either.amount }
"""
    till = "export interface Price { amount: number }\nexport interface Cost { amount: number }\n"
    with _project(tmp_path, build_graph(tmp_path / "code", {"till.ts": till, "use.ts": code})) as project:
        page = draw(project, {"at": "till.ts:Price.amount:Field"}, {})
    assert {row["label"]: row["names"][0]["why"] for row in page["rows"] if row["names"]} == {
        "read": "reads it in lines 2, 3 (uncertain)",
        "set": "sets it in line 4: 1; in line 5 (uncertain): 2",
        "may": "may read it in line 6",
    }


def test_the_page_of_a_constant_names_who_sets_it(tmp_path: Path) -> None:
    touches = [("setMode:Function", EdgeType.WRITES, [31], [(31, '"fast"')]), ("Till.add:Method", EdgeType.REFERENCES, [25], [])]
    with _project(tmp_path, _with_a_value("Constant", "Mode", 18, touches)) as project:
        page = draw(project, {"at": "till.go:Mode:Constant"}, {})
    said = {row["label"]: row["names"][0]["why"] for row in page["rows"] if row["names"]}
    assert said == {"Till.add": "refers to it", "setMode": 'sets it in line 31: "fast"'}


def test_dead_code_has_the_commands_grades_and_numbers(tmp_path: Path) -> None:
    graph = _graph(SHOP | {"flags.py": ""}, SHOP_LINKS, dead="spare")
    for name, detail, status in (("OLD", "confirmed", "dead"), ("MAYBE", "low_confidence", "suspected")):
        said = {"dead_status": status, "dead_reason": "a reason", "dead_detail": detail}
        graph.add_node(
            Node(
                id=f"flags.py:{name}:Constant",
                name=name,
                kind=NodeKind.CONSTANT,
                file_path="flags.py",
                start_line=1,
                end_line=1,
                metadata=said,
            )
        )
    with _project(tmp_path, graph) as project:
        command = dead_data(project.store)["counts"]
        mark = draw(project, {}, {"dead": ""}, names=1)["mark"]
    assert (
        (mark["certain"], mark["direct"], mark["perhaps"])
        == (command["confirmed"], command["unreachable"], command["possibly"])
        == (2, 0, 1)
    )
    assert {(name["name"], name["rank"]) for name in mark["names"]} == {("spare", 0), ("OLD", 0), ("MAYBE", 2)}


def test_what_comes_from_outside_is_named_and_opens(tmp_path: Path) -> None:
    (tmp_path / "shop.py").write_text("import requests\n\n\ndef total(): return 1\n")
    graph = _graph({"shop.py": "total", "tests/test_shop.py": "test_total"})
    graph.add_node(Node(id="<external>:requests:ExternalModule", name="requests", kind=NodeKind.EXTERNAL_MODULE, file_path="<external>"))
    for file in ("shop.py:shop.py:File", "tests/test_shop.py:test_shop.py:File"):
        graph.add_edge(
            Edge(source_id=file, target_id="<external>:requests:ExternalModule", type=EdgeType.IMPORTS, confidence=1.0, metadata={})
        )
    with _project(tmp_path, graph) as project:
        [found] = find(project, None, "requests")
        seen = draw(project, {"at": found["at"]}, {})
        one, file = draw(project, {"at": "shop.py:total:Function"}, {}), draw(project, {"in": "shop.py"}, {})
        whole = draw(project, {}, {"break": found["at"]})["mark"]
    assert (whole["subject"]["name"], whole["count"]) == ("requests", 1)
    assert _labels(seen) == ["shop.py", "requests"]
    assert seen["rows"][0]["code"] == ["import requests"]
    assert (seen["mark"]["count"], seen["mark"]["test_files"]) == (1, 1)
    assert [x["name"] for x in one["file_outside"]] == [x["name"] for x in file["outside"]] == ["requests"]


def test_every_marked_name_is_on_a_page_of_the_list(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(drawing, "MOST_NAMES", 3)
    unused = [f"f{i}" for i in range(8)]
    with _project(tmp_path, _graph({"one.py": " ".join(unused)}, dead=" ".join(unused))) as project:
        pages = [draw(project, {"in": "one.py"}, {"dead": ""}, names=page)["mark"] for page in (1, 2, 3, 4)]
    assert [(mark["start"], len(mark["names"]), mark["listed"]) for mark in pages] == [(0, 3, 8), (3, 3, 8), (6, 2, 8), (9, 0, 8)]
    assert [name["name"] for mark in pages for name in mark["names"]] == unused


ROUTE = "endpoint:GET:/members/{id}"


def _members() -> KnowledgeGraph:
    """A page that asks for a member, a second way that only may reach the route, and the server's function behind it."""
    files = {"web/member.ts": "load show", "web/old.ts": "guess", "api.py": "get_member read", "web/tests/a.ts": "test_load"}
    graph = _graph(files, [("show", "load", CALLS), ("get_member", "read", CALLS), ("load", "get_member", CALLS)])
    graph.add_node(Node(id=ROUTE, name="GET /members/{id}", kind=NodeKind.ENDPOINT, file_path="api.py", start_line=1, end_line=1))
    graph.add_edge(Edge(source_id=ROUTE, target_id="api.py:get_member:Function", type=EdgeType.ROUTES_TO, confidence=1.0, metadata={}))
    for path, sender, line, sure in (
        ("web/member.ts", "load", 3, 1.0),
        ("web/old.ts", "guess", 1, 0.33),
        ("web/tests/a.ts", "test_load", 1, 1.0),
    ):
        request = f"apicall:GET:/members/:param:{path}:{line}:1"
        said = {"caller": f"{sender}:Function"}
        graph.add_node(Node(id=request, name="GET /members/:param", kind=NodeKind.API_CALL, file_path=path, start_line=line, metadata=said))
        graph.add_edge(Edge(source_id=request, target_id=ROUTE, type=EdgeType.CALLS_ENDPOINT, confidence=sure, metadata={}))
    return graph


def test_a_route_is_found_and_stands_between_who_asks_for_it_and_its_handler(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    (tmp_path / "web/member.ts").write_text("export const load = (id) =>\n  // who is it\n  fetch(`/members/${id}`)\n")
    (tmp_path / "api.py").write_text("@app.get('/members/{id}')\n")
    with _project(tmp_path, _members()) as project:
        assert find(project, None, "/members")[0] == {
            "name": "GET /members/{id}",
            "kind": "endpoint",
            "where": "api.py, line 1",
            "at": ROUTE,
        }
        route = draw(project, {"at": ROUTE}, {})
        handler, sender = (draw(project, {"at": f"{path}:Function"}, {}) for path in ("api.py:get_member", "web/member.ts:load"))
        request = draw(project, {"at": "apicall:GET:/members/:param:web/member.ts:3:1"}, {})
    assert _labels(route) == ["load", "guess", "GET /members/{id}", "get_member"]
    assert (route["rows"][0]["sub"], route["rows"][0]["code"]) == ("web/member.ts, line 3", ["fetch(`/members/${id}`)"])
    assert [row["names"][0]["why"] for row in route["rows"][:2]] == ["sends a request to it", "may send a request to it"]
    assert route["rows"][3]["via"] == "routes to it"
    assert _links(route, "red") == {("load", "GET /members/{id}")}
    mark = route["mark"]  # load and, through it, show; guess only perhaps; one test
    assert (mark["count"], mark["direct"], mark["perhaps"], mark["in_tests"], mark["test_files"]) == (2, 1, 1, 1, 1)
    assert "GET /members/{id}" in _labels(handler) and handler["mark"]["entry"] == "route"
    assert {row["label"]: row.get("via") for row in sender["rows"]}["GET /members/{id}"] == "sends a request to it"
    assert request["one"]["name"] == "load"  # a request is the function that sends it


def test_what_only_may_be_says_so_and_is_counted_apart(tmp_path: Path) -> None:
    links = [("sure", "base", CALLS), ("perhaps", "base", CALLS, 0.6), ("behind", "perhaps", CALLS), ("test_it", "perhaps", CALLS)]
    with _project(tmp_path, _graph({"a.py": "base sure perhaps behind", "tests/test_a.py": "test_it"}, links)) as project:
        whole, one = draw(project, {}, {"break": "a.py:base:Function"}, names=1), draw(project, {"at": "a.py:base:Function"}, {})
        said = impact_data(project.store, "a.py:base:Function")
    mark = whole["mark"]
    assert (mark["count"], mark["perhaps"]) == (1, 2)
    assert (mark["in_tests"], mark["test_files"], mark["test_files_perhaps"]) == (1, 0, 1)
    assert mark["count"] + mark["perhaps"] + mark["in_tests"] == sum(said["counts"].values())
    assert _links(whole, "red") == {("sure", "base")}
    assert {row["label"] for row in whole["rows"] if row["hits"]} == {"sure"}
    assert {name["name"]: (name["sure"], name["why"]) for name in mark["names"]} == {
        "sure": (True, "calls it"),
        "perhaps": (False, "may call it"),
        "behind": (False, "2 steps away"),
        "test_it": (False, "2 steps away"),
    }
    assert {row["label"]: (row["hits"], row["names"][0]["why"]) for row in one["rows"][:2]} == {
        "sure": (1, "calls it"),
        "perhaps": (0, "may call it"),
    }
    assert (one["one"]["users"], one["one"]["perhaps"]) == (2, 1)


def test_code_outside_of_functions_uses_what_it_calls(tmp_path: Path) -> None:
    (tmp_path / "job.py").write_text("def main(): run()\n\n\nmain()\n")
    links = [("job.py:job.py:File", "main", CALLS), ("job.py:job.py:File", "run", EdgeType.IMPORTS), ("main", "run", CALLS)]
    with _project(tmp_path, _graph({"job.py": "main", "tool.py": "run"}, links)) as project:
        main, run, whole = (
            draw(project, {"at": "job.py:main:Function"}, {}),
            draw(project, {"at": "tool.py:run:Function"}, {}),
            draw(project, {}, {"break": "tool.py:run:Function"}),
        )
        opened = draw(project, {"at": "job.py:job.py:File"}, {})
    assert _labels(main) == ["job.py", "main", "run"]
    assert (main["rows"][0]["sub"], main["rows"][0]["code"], main["rows"][0]["open"]) == ("line 4", ["main()"], {"in": "job.py"})
    assert main["mark"]["count"] == 1
    assert _labels(run) == ["main", "run"]  # that job.py imports it says no more than that main calls it
    assert _labels(whole) == ["job.py", "main", "run"]
    assert whole["rows"][0]["sub"] == "outside of functions"
    assert opened["level"] == "function" and "main" in _labels(opened)


@pytest.mark.parametrize("scope", [{"at": "a.py:renamed:Function"}, {"in": "old/"}, {"in": "old.py"}, {"group": "community:9:Community"}])
def test_what_is_no_longer_there_is_named_and_the_project_drawn(tmp_path: Path, scope: dict[str, str]) -> None:
    with _project(tmp_path, _graph({"a.py": "one two"})) as project:
        assert draw(project, {}, {})["gone"] == ""
        seen = draw(project, scope, {})
    assert (seen["gone"], sorted(_labels(seen)), seen["scope"]) == (next(iter(scope.values())), ["one", "two"], {})


def test_a_function_that_is_gone_leaves_the_folder_where_it_is(tmp_path: Path) -> None:
    with _project(tmp_path, _graph({"shop/a.py": "one two", "lib/b.py": "three"}, [("one", "two", CALLS)])) as project:
        seen = draw(project, {"in": "shop/", "calls": "1"}, {"break": "shop/a.py:renamed:Function"})
        both = draw(project, {"in": "shop/", "group": "community:9:Community"}, {})
    assert (seen["gone"], seen["scope"], seen["mark"]["subject"]["name"]) == (
        "shop/a.py:renamed:Function",
        {"in": "shop/", "calls": "1"},
        "two",
    )
    assert (both["gone"], both["scope"], sorted(_labels(both))) == ("community:9:Community", {"in": "shop/"}, ["one", "two"])


def test_a_route_that_nobody_here_asks_for_is_not_said_to_break_nothing(tmp_path: Path) -> None:
    graph = _graph({"app.py": "read other"}, [("other", "read", CALLS)])
    graph.add_node(
        Node(id="endpoint:GET:/cart/:id", name="GET /cart/:id", kind=NodeKind.ENDPOINT, file_path="app.py", start_line=1, end_line=1)
    )
    graph.add_edge(
        Edge(source_id="endpoint:GET:/cart/:id", target_id="app.py:read:Function", type=EdgeType.ROUTES_TO, confidence=1.0, metadata={})
    )
    with _project(tmp_path, graph) as project:
        route, handler = (draw(project, {"at": i}, {}) for i in ("endpoint:GET:/cart/:id", "app.py:read:Function"))
        whole = draw(project, {}, {"break": "app.py:read:Function"})["mark"]
        ways = trace_payload(project.store, {"source": "endpoint:GET:/cart/:id", "target": "app.py:read:Function"})["paths"]
    assert [step["how"] for step in ways[0]["steps"]] == ["", "routes to it"]  # also along calls only
    assert [(seen["mark"]["entry"], seen["mark"]["entries"], seen["one"]["users"], seen["one"]["uses"]) for seen in (route, handler)] == [
        ("route", 0, 0, 1),
        ("route", 1, 1, 0),  # a route leads to it and uses nothing
    ]
    assert (whole["entry"], whole["entries"], whole["note"]) == ("route", 1, "")  # the drawing of its folder says it, too


def test_a_helper_of_the_tests_breaks_the_tests_that_use_it(tmp_path: Path) -> None:
    graph = _graph(
        {"tests/helper.py": "filled", "tests/test_a.py": "test_one test_two"}, [(t, "filled", CALLS) for t in ("test_one", "test_two")]
    )
    with _project(tmp_path, graph) as project:
        seen = draw(project, {"at": "tests/helper.py:filled:Function"}, {})
    assert (seen["one"]["users"], seen["mark"]["count"], seen["mark"]["direct"], len(seen["red"])) == (2, 2, 2, 2)
    assert seen["scope"] == {"at": "tests/helper.py:filled:Function", "tests": "1"}  # the way back leads to the tests


def test_as_many_use_it_as_break_directly(tmp_path: Path) -> None:
    """Making a class runs its constructor, or the one that it inherits, and a script that runs its own main() uses what that uses."""
    graph = _graph({"shop.py": "fill", "run.py": "main other", "far.py": "x"}, [("main", "fill", CALLS)])
    ids = {}
    for name, kind, line in (("Cart", NodeKind.CLASS, 5), ("Cart.__init__", NodeKind.METHOD, 6), ("Gift", NodeKind.CLASS, 9)):
        ids[name] = f"shop.py:{name}:{kind.value}"
        graph.add_node(Node(id=ids[name], name=name.rpartition(".")[2], kind=kind, file_path="shop.py", start_line=line, end_line=line + 1))
    (tmp_path / "shop.py").write_text(
        "def fill():\n    Cart()\n\n\nclass Cart:\n    def __init__(self): ...\n\n\nclass Gift(Cart):\n    pass\n"
    )
    for a, b, said in (
        ("Cart", "Cart.__init__", {"resolution_tier": "constructor_init"}),
        ("Gift", "Cart.__init__", {"resolution_tier": "constructor_init"}),
    ):
        graph.add_edge(Edge(source_id=ids[a], target_id=ids[b], type=CALLS, confidence=1.0, metadata=said))
    graph.add_edge(Edge(source_id=ids["Cart"], target_id=ids["Cart.__init__"], type=EdgeType.DEFINES, confidence=1.0, metadata={}))
    graph.add_edge(Edge(source_id="shop.py:fill:Function", target_id=ids["Cart"], type=CALLS, confidence=1.0, metadata={"call_line": 2}))
    file = "run.py:run.py:File"
    graph.add_edge(Edge(source_id=file, target_id="shop.py:fill:Function", type=EdgeType.IMPORTS, confidence=1.0, metadata={}))
    graph.add_edge(Edge(source_id=file, target_id="run.py:main:Function", type=CALLS, confidence=1.0, metadata={}))
    graph.add_edge(
        Edge(source_id="far.py:far.py:File", target_id="shop.py:fill:Function", type=EdgeType.IMPORTS, confidence=1.0, metadata={})
    )
    graph.add_edge(Edge(source_id=ids["Gift"], target_id=ids["Cart"], type=EdgeType.EXTENDS, confidence=1.0, metadata={}))
    with _project(tmp_path, graph) as project:
        made, filled, cart = (draw(project, {"at": i}, {}, names=1) for i in (ids["Cart.__init__"], "shop.py:fill:Function", ids["Cart"]))
        [way] = trace_payload(project.store, {"source": "shop.py:fill:Function", "target": ids["Cart.__init__"]})["paths"]
    assert [step["how"] for step in way["steps"]] == ["", "calls it in line 2", "runs it when one is made"]
    assert {row["label"]: row["names"][0]["why"] for row in cart["rows"] if row["hits"]} == {"fill": "calls it", "Gift": "extends it"}
    assert {(row["label"], row["code"][0], row["names"][0]["why"]) for row in made["rows"] if row["hits"]} == {
        ("fill", "Cart()", "calls it"),
        ("Cart", "def __init__(self): ...", "runs it when one is made"),
        ("Gift", "class Gift(Cart):", "runs it when one is made"),
    }
    assert {name["name"]: name["why"] for name in filled["mark"]["names"]} == {
        "main": "calls it",
        "far.py": "imports it",
        "run.py": "2 steps away",
    }
    assert [held["name"] for held in cart["one"]["holds"]] == ["__init__"]
    for seen in (made, filled, cart):
        assert seen["one"]["users"] == seen["mark"]["direct"] == sum(row["hits"] for row in seen["rows"])


def test_a_filter_moves_nothing_between_the_small_folders(tmp_path: Path) -> None:
    """Which folders are small is said by all that is in them: by their classes alone s1 would be none of them."""
    files = {f"src/{folder}/m{k}.py": " ".join(f"{folder}{k}x{n}" for n in range(30)) for folder in ("big", "wide") for k in range(10)}
    files |= {f"src/s{k}/a.py": f"s{k}" for k in range(4)}
    graph = _graph(files)
    for path in files:
        for k in range({"src/s0/a.py": 0, "src/s1/a.py": 3}.get(path, 1)):
            graph.add_node(
                Node(id=f"{path}:C{k}:Class", name=f"C{k}", kind=NodeKind.CLASS, file_path=path, start_line=90 + k, end_line=90 + k)
            )
    with _project(tmp_path, graph) as project:
        for kind, in_them in (({}, 9), ({"kind": "class"}, 5), ({"kind": "function"}, 4)):
            [small] = [row for row in draw(project, kind, {})["rows"] if row["open"]["in"].endswith("*")]
            behind = draw(project, {**kind, **small["open"]}, {})
            assert (small["size"], behind["gone"], sum(behind["kinds"].values())) == (in_them, "", in_them), kind
        nothing = draw(project, {"in": "src/s0/", "kind": "class"}, {})
    assert (nothing["none"], nothing["scope"], _labels(nothing)) == ("class", {"in": "src/s0/"}, ["s0"])  # then all that is there


def test_a_diff_is_read_once_until_something_in_it_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path, check=True, capture_output=True)

    code, new = "def one(): return {}\ndef two(): return {}\n", tmp_path / "new.py"
    (tmp_path / "a.py").write_text(code.format("a", "b"))
    (tmp_path / ".gitignore").write_text(".code-intel/\n")
    git("init", "-q")
    git("add", "a.py", ".gitignore")
    git("commit", "-qm", "first")
    asked = []
    monkeypatch.setattr(drawing, "changes_payload", lambda *a, **k: asked.append(a) or changes_payload(*a, **k))
    with _project(tmp_path, _graph({"a.py": "one two", "new.py": "three four"})) as project:

        def seen(changed: int, files: list[str], ref: str = "") -> None:
            """The same from the kept answer, from another part of the same diff, and from a reader who has kept nothing."""
            drawings = [draw(project, scope, {"changes": ref})["mark"] for scope in ({}, {"by": "group"})]
            drawings.append(draw(Project(project.store, tmp_path, tmp_path / ".code-intel"), {}, {"changes": ref})["mark"])
            assert [(mark["changed_total"], mark["files"]) for mark in drawings] == [(changed, files)] * 3

        steps: list[tuple[Callable[[], object], int, list[str]]] = [
            (lambda: None, 0, []),
            (lambda: (tmp_path / "a.py").write_text(code.format("a", "2")), 1, ["a.py"]),
            (lambda: (tmp_path / "a.py").write_text(code.format("1", "b")), 1, ["a.py"]),
            (lambda: new.write_text("def three(): pass\ndef four(): pass\n"), 3, ["a.py", "new.py"]),  # git does not know it yet
            (lambda: new.write_text("def three(): pass\n"), 2, ["a.py", "new.py"]),
            (lambda: new.write_bytes("def three(): return 'caf\xe9'\n".encode("latin-1")), 2, ["a.py", "new.py"]),
            (new.unlink, 1, ["a.py"]),
            (lambda: git("commit", "-qam", "second"), 0, []),
        ]
        for n, (step, changed, files) in enumerate(steps, 1):
            step()
            seen(changed, files)
            assert len(asked) == 2 * n  # once for the project that keeps it, once for the one that has nothing
        seen(1, ["a.py"], "HEAD~1..HEAD")
        refused = draw(project, {}, {"changes": "--output=x"})["mark"]["error"]
    assert "--output=x" in refused and not (tmp_path / "x").exists()


def test_a_diff_that_only_takes_away_says_what_still_uses_it(tmp_path: Path) -> None:
    def git(*args: str) -> None:
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args], cwd=tmp_path, check=True, capture_output=True)

    (tmp_path / "a.py").write_text("def gone():\n    pass\n")
    (tmp_path / "b.py").write_text("from a import gone\n\n\ndef user():\n    gone()\n")
    git("init", "-q")
    git("add", ".")
    git("commit", "-qm", "first")
    (tmp_path / "a.py").unlink()
    graph = KnowledgeGraph()
    for name, kind, last in (("b.py", NodeKind.FILE, None), ("user", NodeKind.FUNCTION, 5)):
        graph.add_node(Node(id=f"b.py:{name}:{kind.value}", name=name, kind=kind, file_path="b.py", start_line=4, end_line=last))
    with _project(tmp_path, graph) as project:
        mark = draw(project, {}, {"changes": ""})["mark"]
    assert (mark["changed_total"], mark["files"]) == (0, ["a.py"])
    assert mark["count"] and [gone["name"] for gone in mark["removed"]] == ["gone"]


def test_a_function_says_with_what_its_file_changes_and_what_it_is_a_step_of(tmp_path: Path) -> None:
    graph = _graph({"a.py": "one", "b.py": "two"}, [("a.py:a.py:File", "b.py:b.py:File", EdgeType.COUPLED_WITH)])
    graph.add_node(Node(id="process:0", name="Pay an order", kind=NodeKind.PROCESS, file_path=""))
    graph.add_edge(Edge(source_id="b.py:two:Function", target_id="process:0", type=EdgeType.STEP_IN_PROCESS, confidence=1.0, metadata={}))
    with _project(tmp_path, graph) as project:
        two, file = draw(project, {"at": "b.py:two:Function"}, {}), draw(project, {"in": "a.py"}, {})
    assert (two["together"], two["steps"], file["together"], file["steps"]) == (["a.py"], ["Pay an order"], ["b.py"], [])


def _constant(graph: KnowledgeGraph, path: str, name: str, *, dead: bool = False) -> str:
    said = {"dead_status": "dead", "dead_reason": "a reason", "dead_detail": "confirmed"} if dead else {}
    graph.add_node(
        Node(id=f"{path}:{name}:Constant", name=name, kind=NodeKind.CONSTANT, file_path=path, start_line=1, end_line=1, metadata=said)
    )
    return f"{path}:{name}:Constant"


@pytest.mark.parametrize("many", [False, True], ids=["functions", "folders"])
def test_the_number_over_the_drawing_is_the_sum_of_its_rows(tmp_path: Path, many: bool) -> None:
    """Also for what is no function: constants in a file that has none, code outside of functions; for each kind, for tests and groups."""
    files = {"a/one.py": "f g h", "a/b/two.py": "p q r", "c/limits.py": "", "run.py": "", "tests/test_f.py": "test_f"}
    files |= {f"more/{i % 5}/m{i}.py": f"x{i} y{i}" for i in range(30 if many else 0)}
    links = [("g", "f", CALLS), ("p", "f", CALLS), ("run.py:run.py:File", "f", CALLS), ("test_f", "f", CALLS), ("test_f", "g", CALLS)]
    graph = _graph(files, links, ["f g h", "p q r"], dead="h r")
    _constant(graph, "c/limits.py", "OLD", dead=True)
    user = _constant(graph, "c/limits.py", "TABLE")
    graph.add_edge(Edge(source_id=user, target_id="a/one.py:f:Function", type=CALLS, confidence=1.0, metadata={}))
    with _project(tmp_path, graph) as project:
        for question, whole in (({"break": "a/one.py:f:Function"}, 4), ({"dead": ""}, 3)):
            for scope in ({}, {"by": "group"}, {"kind": "function"}, {"tests": "1"}, {"calls": "1"}, {"in": "a/"}, {"in": "c/limits.py"}):
                seen = draw(project, scope, question)
                mark, rows = seen["mark"], seen["rows"]
                assert mark["count"] == sum(row["hits"] for row in rows), (scope, question)
                assert mark["count"] + mark["elsewhere"] == whole + (len(rows) if "tests" in scope and "break" in question else 0)
                if seen["level"] != "function":
                    assert sum(seen["kinds"].values()) == sum(row["size"] for row in rows), scope
        constants = draw(project, {"in": "c/limits.py"}, {})
    assert constants["kinds"] == {"constant": 2}
    assert {"OLD", "TABLE"} <= set(_labels(constants))


def test_a_row_opens_what_it_says_also_in_a_group_and_for_one_kind(tmp_path: Path) -> None:
    rng = random.Random(5)
    files = {f"{'/'.join(rng.choice('abcdefgh') for _ in range(rng.randint(1, 4)))}/m{i}.py": f"f{i} g{i}" for i in range(300)}
    files["tests/test_a.py"] = "test_a test_b"
    names = [name for path, both in files.items() if "tests/" not in path for name in both.split()]
    group = " ".join(name for name in names if name.startswith("f") or int(name[1:]) < 40)
    with _project(tmp_path, _graph(files, groups=[f"{group} test_a"])) as project:
        for start in ({"group": "community:0:Community"}, {"kind": "function"}, {"tests": "1"}, {}):
            opened, places = 0, [start]
            while places:
                scope = places.pop()
                seen = draw(project, scope, {})
                assert seen["rows"] and not seen["gone"], scope
                if seen["level"] == "function":
                    continue
                beside = Counter(row["open"]["at"].partition(":")[0] for row in seen["rows"] if "at" in row["open"])
                for row in [row for row in seen["rows"] if "at" not in row["open"]]:
                    below = {**{key: scope[key] for key in ("kind",) if key in scope}, **row["open"]}  # as the page does it
                    assert sum(draw(project, below, {})["kinds"].values()) == row["size"] + beside[row["open"].get("in")], below
                    places.append(below)
                    opened += 1
            assert opened or "tests" in start


def test_an_unused_import_is_no_find_and_opens_its_file(tmp_path: Path) -> None:
    graph = _graph({"a.py": "one"})
    file = graph.get_node("a.py:a.py:File")
    assert file
    file.metadata = {"dead_imports": [["sys", 1, "sys", "nothing reads it"]]}
    with _project(tmp_path, graph) as project:
        dead = draw(project, {}, {"dead": ""}, names=1)
        assert [(name["name"], name["open"]) for name in dead["mark"]["names"]] == [("sys", {"in": "a.py"})]
        assert find(project, None, "sys") == []
        assert draw(project, {"at": "a.py:sys@1:Import"}, {})["level"] == "function"


def test_a_function_inside_another_one_can_be_opened(tmp_path: Path) -> None:
    with _project(tmp_path, _graph({"a.py": "outer inner"}, [("outer", "inner", EdgeType.DEFINES)])) as project:
        assert _labels(draw(project, {"at": "a.py:inner:Function"}, {})) == ["outer", "inner"]


def test_what_only_tests_use_says_so(tmp_path: Path) -> None:
    with _project(
        tmp_path, _graph({"tests/help.py": "helper test_a test_b"}, [("test_a", "helper", CALLS), ("test_b", "helper", CALLS)])
    ) as project:
        assert draw(project, {}, {})["mark"]["subject"]["name"] == "helper"  # a project of tests only has something to show, too
    (tmp_path / "two").mkdir()
    with _project(tmp_path / "two", _graph(SHOP, [("test_total", "spare", CALLS)])) as project:
        spare, receipt = (draw(project, {"at": f"shop.py:{name}:Function"}, {}) for name in ("spare", "receipt"))
    assert (spare["one"]["users"], spare["one"]["tests"], spare["mark"]["note"]) == (0, 1, "")
    assert receipt["mark"]["note"].startswith(UNSEEN)  # nobody was found, which is no proof that there is nobody


def test_the_line_of_a_call_is_the_one_that_the_build_saw(tmp_path: Path) -> None:
    (tmp_path / "shop.py").write_text(
        'def price(): ...\n\n\ndef total():\n    """The price of all: price by price."""\n    return price()\n'
    )
    graph = KnowledgeGraph()
    graph.add_node(Node(id="shop.py:shop.py:File", name="shop.py", kind=NodeKind.FILE, file_path="shop.py"))
    for name, first, last in (("price", 1, 1), ("total", 4, 6)):
        graph.add_node(
            Node(id=f"shop.py:{name}:Function", name=name, kind=NodeKind.FUNCTION, file_path="shop.py", start_line=first, end_line=last)
        )
    call = Edge(
        source_id="shop.py:total:Function", target_id="shop.py:price:Function", type=CALLS, confidence=1.0, metadata={"call_line": 6}
    )
    graph.add_edge(call)
    with _project(tmp_path, graph) as project:
        price, total = (draw(project, {"at": f"shop.py:{name}:Function"}, {}) for name in ("price", "total"))
        whole = draw(project, {}, {"break": "shop.py:price:Function"})
    assert (price["rows"][0]["sub"], price["rows"][0]["code"]) == ("shop.py, line 6", ["return price()"])
    assert total["rows"][1]["code"] == ["return price()"]
    assert [row["names"][0]["why"] for row in whole["rows"] if row["hits"]] == ["calls it in line 6"]


def test_a_part_shows_what_is_surely_used_before_what_only_may_be(tmp_path: Path) -> None:
    links = [("a", "guessed", CALLS, 0.6), ("b", "guessed", CALLS, 0.6), ("c", "guessed", CALLS, 0.6), ("a", "used", CALLS)]
    with _project(tmp_path, _graph({"a.py": "a b c guessed used"}, links)) as project:
        assert draw(project, {}, {})["mark"]["subject"]["name"] == "used"
    (tmp_path / "two").mkdir()
    with _project(tmp_path / "two", _graph({"a.py": "a b c guessed used", "b.py": "far"}, links[:3])) as project:
        mark = draw(project, {}, {})["mark"]
        far = draw(project, {"in": "b.py"}, {"break": mark["subject"]["id"]})["mark"]
    assert (mark["subject"]["name"], mark["count"], mark["perhaps"]) == ("guessed", 0, 3)
    assert (far["count"], far["perhaps"], far["perhaps_elsewhere"]) == (0, 0, 3)  # where none of them is, the page still knows of them


def test_the_graph_in_memory_gives_the_same_drawing(tmp_path: Path) -> None:
    """The server's page asks what the agents' tools read, not the database (code_intel/mcp/serving.py)."""
    with _project(tmp_path, _members()) as project:
        project.store.close()
        reader = GraphStore(tmp_path / ".code-intel" / "graph.db")
        reader.init_db(read_only=True)
        held = serving_graph(reader)
        assert isinstance(held, ServingGraph)
        for scope, question in (
            ({}, {}),
            ({}, {"break": "api.py:read:Function"}),
            ({"at": ROUTE}, {}),
            ({"at": "api.py:get_member:Function"}, {}),
        ):
            stored, served = (
                draw(Project(reader, tmp_path, tmp_path / ".code-intel", graph), scope, question, 1) for graph in (None, held)
            )
            assert stored == served
        reader.close()


def test_the_pages_of_a_full_part_add_up_and_lead_both_ways(tmp_path: Path) -> None:
    names = [f"f{i}" for i in range(2 * MOST_ROWS + 50)]
    with _project(tmp_path, _graph({"one.py": " ".join(names)}, dead=" ".join(names))) as project:
        pages = [
            draw(project, {"in": "one.py", **skip}, {"dead": ""})
            for skip in ({}, {"skip": "300"}, {"skip": "600"}, {"skip": "9999"}, {"skip": "abc"})
        ]
    for seen in pages:
        assert seen["mark"]["count"] == sum(row["hits"] for row in seen["rows"]) == len(names)
    assert [sorted(row["label"] for row in seen["rows"] if "at" not in row["open"]) for seen in pages] == [
        ["350 more"],
        ["300 before these", "50 more"],
        ["600 before these"],
        ["600 before these"],
        ["350 more"],
    ]


def test_a_row_and_the_page_behind_it_speak_of_the_same(tmp_path: Path) -> None:
    """The first view chooses a function; the page behind a row is asked about that one, as the browser does it."""
    files = {f"p{i}/m{k}.py": f"a{i}{k} b{i}{k}" for i in range(4) for k in range(6)} | {
        "base.py": "root",
        "limits.py": "",
        "p1/limits.py": "x1 x2 x3",
    }
    links = [(f"a{i}{k}", "root", CALLS) for i in range(4) for k in range(6)] + [
        (f"b{i}{k}", f"b{i}0", CALLS) for i in range(4) for k in range(1, 6)
    ]
    graph = _graph(files, links, ["x1 x2 x3", " ".join(f"a0{k} b0{k}" for k in range(6))])
    for path in ("limits.py", "p1/limits.py"):  # its functions, if it has any, are all in a group; the constant is in none
        graph.add_edge(
            Edge(source_id=_constant(graph, path, "TABLE"), target_id="base.py:root:Function", type=CALLS, confidence=1.0, metadata={})
        )
    with _project(tmp_path, graph) as project:
        for start in ({}, {"by": "group"}, {"kind": "function"}):
            first = draw(project, start, {})
            question = {"break": first["mark"]["subject"]["id"]}
            assert first["mark"]["subject"]["name"] == "root"
            places = [(start, row) for row in first["rows"]]
            while places:
                scope, row = places.pop()
                if "at" in row["open"]:
                    continue
                below = {**{key: scope[key] for key in ("kind",) if key in scope}, **row["open"]}
                seen = draw(project, below, question)
                assert (seen["mark"]["count"], seen["gone"]) == (row["hits"], ""), below
                if seen["level"] != "function":  # there a file's row is only its code outside of functions
                    places += [(below, more) for more in seen["rows"]]


@pytest.mark.parametrize(
    ("scope", "gone"),
    [
        ({"in": "shop"}, ""),
        ({"in": "shop/car"}, "shop/car"),
        ({"in": "shop/cart.ts"}, "shop/cart.ts"),
        ({"in": "old/*"}, "old/*"),
        ({"in": "shop/*"}, "shop/*"),
    ],
)
def test_a_folder_needs_no_slash_and_the_start_of_a_name_is_no_place(tmp_path: Path, scope: dict[str, str], gone: str) -> None:
    with _project(tmp_path, _graph({"shop/cart.tsx": "one two", "lib/b.py": "three"})) as project:
        seen = draw(project, scope, {})
    assert (seen["gone"], len(seen["rows"])) == (gone, 3 if gone else 2)


def test_a_small_community_opens_by_its_old_link(tmp_path: Path) -> None:
    with _project(tmp_path, _graph({"a.py": "one two three"}, groups=["one two"])) as project:
        seen = draw(project, {"group": "community:0:Community"}, {})
    assert (sorted(_labels(seen)), seen["group"], seen["gone"]) == (["one", "two"], "group 0", "")


def test_two_functions_that_call_each_other_show_their_own_lines(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def ping():\n    x = 1\n    pong()\n\n\ndef pong():\n    ping()\n")
    graph = KnowledgeGraph()
    graph.add_node(Node(id="a.py:a.py:File", name="a.py", kind=NodeKind.FILE, file_path="a.py"))
    for name, first, last in (("ping", 1, 3), ("pong", 6, 7)):
        graph.add_node(
            Node(id=f"a.py:{name}:Function", name=name, kind=NodeKind.FUNCTION, file_path="a.py", start_line=first, end_line=last)
        )
    for user, used, line in (("ping", "pong", 3), ("pong", "ping", 7)):
        graph.add_edge(
            Edge(
                source_id=f"a.py:{user}:Function",
                target_id=f"a.py:{used}:Function",
                type=CALLS,
                confidence=1.0,
                metadata={"call_line": line},
            )
        )
    with _project(tmp_path, graph) as project:
        rows = draw(project, {"at": "a.py:ping:Function"}, {})["rows"]
    assert [(row["label"], row["code"][0]) for row in rows] == [("pong", "ping()"), ("ping", "def ping():"), ("pong", "pong()")]


def test_every_line_that_uses_it_is_named(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def twice():\n    once()\n    once()\n\n\ndef once():\n    pass\n")
    graph = _graph({"a.py": "twice once"}, [("twice", "once", CALLS)])
    [link] = [edge for edge in graph.iter_edges() if edge.type == CALLS]
    link.metadata["places"] = [[2, 4], [3, 4]]
    with _project(tmp_path, graph) as project:
        near = draw(project, {"at": "a.py:once:Function"}, {})["rows"][0]
        whole = draw(project, {}, {"break": "a.py:once:Function"}, names=1)["mark"]["names"]
        [way] = trace_payload(project.store, {"source": "twice", "target": "once"})["paths"]
    assert (near["sub"], near["code"], near["names"][0]["why"]) == ("a.py, line 2", ["once()"], "calls it in lines 2, 3")
    assert [name["why"] for name in whole] == ["calls it in lines 2, 3"]
    assert [step["how"] for step in way["steps"]] == ["", "calls it in lines 2, 3"]


def test_with_a_filter_only_what_it_keeps_is_counted_among_the_tests(tmp_path: Path) -> None:
    graph = _graph(SHOP, SHOP_LINKS)
    graph.add_node(Node(id="a.py:Kind:Interface", name="Kind", kind=NodeKind.INTERFACE, file_path="a.py", start_line=1, end_line=1))
    with _project(tmp_path, graph) as project:
        assert draw(project, {}, {})["tests"] == {"count": 1, "files": 1}
        assert draw(project, {"kind": "type"}, {})["tests"] == {"count": 0, "files": 0}


def test_a_path_is_found_as_a_path_and_a_file_has_a_short_name(tmp_path: Path) -> None:
    links = [("run/main.py:main.py:File", "main", CALLS)]
    with _project(tmp_path, _graph({"run/main.py": "main", "run/other.py": "x"}, links)) as project:
        assert [found["name"] for found in find(project, None, "run/main")] == ["run/main.py"]
        mark = draw(project, {"in": "run/main.py"}, {})["mark"]
        entry = draw(project, {"at": "run/main.py:main:Function"}, {})["mark"]["entry"]
    assert ([name["short"] for name in mark["names"]], mark["subject"]["short"], entry) == (["main.py"], "main", "")
