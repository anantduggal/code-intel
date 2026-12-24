"""The ``sql`` tool: what a question from outside gets back, and what it cannot do. test_security_s1.py replays attacks."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolResult

import code_intel.db
from code_intel import question
from code_intel.constants import EdgeType, NodeKind
from code_intel.db import BadQuestion, GraphStore, UnreadableDatabase
from code_intel.explorer.app import create_mcp_server
from code_intel.graph import KnowledgeGraph
from code_intel.mcp.surface import CORE_TOOLS, enabled_tools
from code_intel.mcp.tools.sql import DEFAULT_ROWS, MOST_ROWS, format_sql
from code_intel.models import Edge, Node

ENDLESS = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) "
NUMBERS = "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n WHERE x < 1500) SELECT x FROM n"
#: 20 MB to put in order.
LONG_SORT = (
    NUMBERS.replace("1500", "50000").replace("SELECT x FROM", "SELECT x, printf('%.*c', 400, 'a') AS y FROM") + " ORDER BY y, x DESC"
)


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    graph = KnowledgeGraph()
    for name, line in (("checkout", 3), ("total", None)):
        graph.add_node(Node(f"shop/cart.py:{name}:Function", name, NodeKind.FUNCTION, "shop/cart.py", start_line=line, is_test=False))
    graph.add_edge(Edge("shop/cart.py:checkout:Function", "shop/cart.py:total:Function", EdgeType.CALLS, 0.9))
    (path := tmp_path / "repo" / ".code-intel" / "graph.db").parent.mkdir(parents=True)
    with GraphStore(path) as store:
        store.init_db()
        store.bulk_load(graph)
    return path


@pytest.fixture()
def store(db: Path) -> Iterator[GraphStore]:
    with GraphStore(db) as opened:
        opened.init_db(read_only=True)
        yield opened


def test_the_reply_has_the_names_of_the_columns_and_a_line_for_each_row(store: GraphStore) -> None:
    asked = "SELECT name, start_line AS line, is_test FROM CodeNode ORDER BY name"
    assert format_sql(store, asked, "STALE\n") == 'STALE\n["name", "line", "is_test"]\n["checkout", 3, false]\n["total", null, false]'
    assert format_sql(store, "SELECT name FROM CodeNode WHERE name = 'no such'", "") == "No rows."


def test_any_value_stays_on_the_line_of_its_row_and_none_is_padded(store: GraphStore) -> None:
    asked = (
        "SELECT 'a | b' || char(10, 133, 8232, 8233) || 'c', 'é', x'00ff', 1e999 UNION ALL SELECT printf('%.*c', 5000, 'x'), 'é', NULL, 0.5"
    )
    _, first, second = format_sql(store, asked, "").splitlines()
    assert first == '["a | b\\n\\u0085\\u2028\\u2029c", "é", "b\'\\\\x00\\\\xff\'", Infinity]'
    assert json.loads(second) == ["x" * 5000, "é", None, 0.5]


def test_a_link_is_asked_by_the_ids_at_its_two_ends(store: GraphStore) -> None:
    asked = (
        "SELECT a.name, b.name, type, confidence FROM CodeRelation JOIN CodeNode a ON a.id = source_id JOIN CodeNode b ON b.id = target_id"
    )
    assert store.ask(asked, 5) == (["name", "name", "type", "confidence"], [("checkout", "total", "CALLS", 0.9)], False)


def test_a_part_of_a_text_that_is_empty_is_in_every_name(store: GraphStore) -> None:
    """Kuzu, which answered this tool before, missed names here."""
    assert store.ask("SELECT count(*) FROM CodeNode WHERE instr(name, '') > 0", 1)[1] == [(2,)]


@pytest.mark.parametrize(("limit", "shown"), [(None, DEFAULT_ROWS), (7, 7), (0, 1), (-5, 1), (99999, MOST_ROWS)])
def test_the_reply_says_when_there_are_more_rows(store: GraphStore, limit: int | None, shown: int) -> None:
    out = format_sql(store, NUMBERS, "") if limit is None else format_sql(store, NUMBERS, "", limit)
    assert out.count("\n[") == shown
    assert out.endswith(f"There are more rows: these are the first {shown}. A reply holds up to {MOST_ROWS} rows (`limit`) and 1 MB.")


def test_all_rows_are_shown_without_a_word_when_they_fit(store: GraphStore) -> None:
    assert "more rows" not in format_sql(store, NUMBERS.replace("1500", "7"), "", 7)


@pytest.mark.parametrize(
    ("asked", "reason"),
    [
        ("SELECT nme FROM CodeNode", "no such column: nme"),
        ("SELECT name FROM Nope", "no such table: Nope"),
        ("SELECT 1; SELECT 2", "one statement"),
        ("SELECT id FROM CodeNode WHERE name = :name", "binding"),
        ("", "there is no SELECT in it"),
        ("-- a comment alone", "there is no SELECT in it"),
        ("SELECT '\0'", "null character"),
        ("SELECT '\ud800'", "surrogates"),
    ],
)
def test_a_question_without_an_answer_says_why_and_the_next_one_works(store: GraphStore, asked: str, reason: str) -> None:
    with pytest.raises(BadQuestion, match=reason) as caught:
        store.ask(asked, 5)
    assert not caught.value.refused
    assert store.ask("SELECT count(*) FROM CodeNode", 5)[1] == [(2,)]


@pytest.mark.parametrize(
    "asked",
    [
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT count(*) FROM n",
        # one step, which takes minutes: SQLite looks at no clock within it
        "SELECT " + " + ".join(f"length(trim(printf('%.*c', 900000 - {i}, 'a'), printf('%.*c', 90000, 'b') || 'a'))" for i in range(40)),
    ],
    ids=["one value", "one step"],
)
def test_a_question_that_never_ends_is_ended(store: GraphStore, monkeypatch: pytest.MonkeyPatch, asked: str) -> None:
    started: list[subprocess.Popen] = []

    class Noted(subprocess.Popen):
        def __init__(self, *args: Any, **more: Any) -> None:
            super().__init__(*args, **more)
            started.append(self)

    monkeypatch.setattr(subprocess, "Popen", Noted)
    monkeypatch.setattr(code_intel.db, "LONGEST_QUESTION_S", 0.2)
    begun = time.monotonic()
    with pytest.raises(BadQuestion, match=r"ended after 0\.2 seconds"):
        store.ask(asked, 5)
    assert time.monotonic() - begun < 5
    assert len(started) == 1 and started[0].returncode is not None  # it is gone, and the next one is not kept waiting
    monkeypatch.undo()
    assert store.ask("SELECT count(*) FROM CodeNode", 5)[1] == [(2,)]


def test_the_process_of_a_question_ends_also_when_nobody_waits_for_it(db: Path) -> None:
    endless = {
        "uri": db.as_uri(),
        "sql": ENDLESS + "SELECT count(*) FROM n",
        "most": 1,
        "room": 9,
        "memory": 1 << 28,
        "disk": 9,
        "seconds": 0.2,
    }
    process = subprocess.Popen([sys.executable, "-I", "-S", question.__file__], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
    process.communicate(json.dumps(endless).encode(), timeout=30)
    assert process.returncode != 0


@pytest.mark.parametrize(
    "asked",
    [
        # reading the text alone, before any step: each name stands for twice the one before it
        "WITH c0(x) AS (SELECT 1)"
        + "".join(f", c{i}(x) AS (SELECT a.x FROM c{i - 1} a, c{i - 1} b)" for i in range(1, 24))
        + " SELECT x FROM c23",
        "WITH RECURSIVE n(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM n) SELECT group_concat(printf('%.*c', 9000000, 'a')) FROM (SELECT x FROM n LIMIT 60)",
    ],
    ids=["reading it", "one value"],
)
def test_a_question_that_needs_much_memory_is_ended(store: GraphStore, asked: str) -> None:
    with pytest.raises(BadQuestion, match="more than 256 MB of memory"):
        store.ask(asked, 5)
    assert store.ask("SELECT count(*) FROM CodeNode", 5)[1] == [(2,)]


def test_more_can_be_sorted_than_a_question_may_hold_in_memory(store: GraphStore, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(code_intel.db, "MOST_MEMORY", 1 << 23)
    assert [x for x, _ in store.ask(LONG_SORT, 2)[1]] == [50000, 49999]
    monkeypatch.setattr(code_intel.db, "LARGEST_SORT", 10 << 20)
    with pytest.raises(BadQuestion, match="it sorts more than"):
        store.ask(LONG_SORT, 2)


def test_where_no_folder_can_be_written_it_sorts_in_memory(store: GraphStore, monkeypatch: pytest.MonkeyPatch) -> None:
    """In a sandbox without write access, for example. The question's process may write no byte then."""

    def none() -> str:
        raise FileNotFoundError("No usable temporary directory found")

    monkeypatch.setattr(tempfile, "gettempdir", none)
    assert [x for x, _ in store.ask(LONG_SORT, 2)[1]] == [50000, 49999]


def test_a_graph_that_is_gone_says_to_build(store: GraphStore) -> None:
    store.path.unlink()
    with pytest.raises(UnreadableDatabase, match="Run `code-intel build`"):
        store.ask("SELECT 1 FROM CodeNode", 1)


def test_a_long_text_in_the_graph_can_be_asked_for(tmp_path: Path) -> None:
    """A table that somebody wrote as one constant, for example."""
    graph = KnowledgeGraph()
    for name, source in (("COUNTRIES", "first" + "x" * 400_000), ("TOWNS", "y" * 1_200_000)):
        graph.add_node(Node(f"a.ts:{name}:Constant", name, NodeKind.CONSTANT, "a.ts", source=source))
    with GraphStore(tmp_path / "graph.db") as store:
        store.init_db()
        store.bulk_load(graph)
        assert store.ask("SELECT name, length(source) FROM CodeNode WHERE instr(source, 'first') > 0", 5)[1] == [("COUNTRIES", 400_005)]
        assert store.ask("SELECT name, substr(source, 1, 3) FROM CodeNode ORDER BY name", 5)[1] == [("COUNTRIES", "fir"), ("TOWNS", "yyy")]
        assert len(store.ask("SELECT * FROM CodeNode WHERE name = 'COUNTRIES'", 5)[1]) == 1
        with pytest.raises(BadQuestion, match="one row of it holds more than 1 MB"):
            store.ask("SELECT * FROM CodeNode WHERE name = 'TOWNS'", 5)


def test_our_functions_take_what_sqlites_own_take(store: GraphStore) -> None:
    asked = (
        "SELECT lower(12), lower(NULL), lower('Ä'), starts_with(12, 1), starts_with('a', NULL), ends_with(NULL, 'a'), ends_with('ab', 'b')"
    )
    assert store.ask(asked, 1)[1] == [("12", None, "ä", 1, None, None, 1)]


@pytest.mark.parametrize(
    ("columns", "rows"),
    [
        ("printf('%.*c', 30000, char(1))", 5),  # JSON writes six signs for one
        ("printf('%.*c', 50000, '😀')", 5),  # four bytes each
    ],
    ids=["control characters", "emoji"],
)
def test_the_rows_of_a_reply_hold_a_megabyte_at_most(store: GraphStore, columns: str, rows: int) -> None:
    out = format_sql(store, f"{ENDLESS}SELECT {columns} FROM n", "", MOST_ROWS)
    assert out.count("\n[") == rows and 800_000 < len(out.encode()) < (1 << 20) + 200
    assert f"There are more rows: these are the first {rows}." in out


@pytest.mark.parametrize(
    "asked",
    [
        "SELECT " + ", ".join(["printf('%.*c', 200000, 'x')"] * 6),
        'WITH t("' + "c" * 200_000 + '") AS (SELECT 1) SELECT ' + ", ".join(["t.*"] * 6) + " FROM t",
        "SELECT zeroblob(60000000), char(128512)",  # as a line of JSON it is many times as long, and writing that takes minutes
    ],
    ids=["values", "names of columns", "a blob"],
)
def test_no_row_is_gigantic(store: GraphStore, asked: str) -> None:
    with pytest.raises(BadQuestion, match="one row of it holds more than 1 MB"):
        store.ask(asked, 5)


def test_the_tool_of_the_server(db: Path) -> None:
    server = create_mcp_server(db)

    def call(**arguments: object) -> tuple[bool, str]:
        out = asyncio.run(server.call_tool("sql", arguments))
        content = out.content if isinstance(out, CallToolResult) else out[0] if isinstance(out, tuple) else out
        return isinstance(out, CallToolResult) and bool(out.isError), "".join(getattr(c, "text", "") for c in content)

    assert call(query=NUMBERS, limit=2)[1].endswith("these are the first 2. A reply holds up to 1000 rows (`limit`) and 1 MB.")
    failed, text = call(query="SELECT nme FROM CodeNode")
    assert failed and "no such column: nme" in text and "qualified_name" in text and "USES_TYPE" in text  # what there is


def test_a_setting_that_names_cypher_serves_sql() -> None:
    assert enabled_tools({"CODE_INTEL_TOOLS": "search,cypher"}) == {"search", "sql"}
    assert "cypher" not in CORE_TOOLS


def test_others_are_answered_while_a_question_runs(db: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """However many wait: they take no thread that the other tools need."""
    monkeypatch.setattr(code_intel.db, "LONGEST_QUESTION_S", 0.2)
    server, ended = create_mcp_server(db, repo_path=db.parents[1]), []

    async def ask(tool: str, **given: str) -> None:
        await server.call_tool(tool, given)
        ended.append(tool)

    async def both() -> None:
        in_line = [asyncio.create_task(ask("sql", query=ENDLESS + "SELECT count(*) FROM n")) for _ in range(40)]
        while not ended:
            await asyncio.sleep(0.05)
        await ask("callers", symbol="total")
        for task in in_line:
            task.cancel()

    asyncio.run(both())
    assert ended.index("callers") < 10
