"""The coupling tool's reply: a heading, then a table of files that change with this one, or why there is none."""

from __future__ import annotations

import json
from typing import Any, cast

from code_intel.db import KuzuAdapter
from code_intel.mcp.formatting import format_symbol_table
from code_intel.mcp.tools.coupling import format_coupling


class FakeAdapter:
    """Answers the file-count query with ``nodes`` and the coupling query with ``pairs``; records each query."""

    def __init__(self, nodes: int | None, pairs: list[list[Any]] | None = None):
        self.nodes, self.pairs = nodes, pairs or []
        self.queries: list[str] = []
        self.params: list[dict[str, Any]] = []

    def query(self, cypher: str, parameters: dict[str, Any] | None = None) -> list[list[Any]]:
        self.queries.append(cypher)
        self.params.append(parameters or {})
        if "count(n)" in cypher:
            return [] if self.nodes is None else [[self.nodes]]
        return self.pairs


def coupling(adapter: FakeAdapter, header: str = "", **options: Any) -> str:
    """The coupling reply for ``a.py`` from the fake graph, with only the options given (so format_coupling's defaults
    are what the other calls test). The cast is safe: format_coupling only calls ``query``."""
    return format_coupling(cast("KuzuAdapter", adapter), "a.py", header, **options)


def pair(other: str, score: float, count: int = 2, commits: list[str] | None = None) -> list[Any]:
    meta = {"co_change_count": count, "sample_commits": commits if commits is not None else []}
    return ["a.py", other, score, json.dumps(meta)]


def test_a_file_not_in_the_graph_is_said_so_and_not_queried_further():
    adapter = FakeAdapter(nodes=0)
    assert coupling(adapter, include_hints=False) == ("# Change Coupling: a.py\n\nFile `a.py` not found in the graph.\n")
    assert len(adapter.queries) == 1
    assert coupling(FakeAdapter(nodes=None), include_hints=False).endswith("not found in the graph.\n")


def test_a_file_without_coupling_says_so_with_its_hints():
    reply = coupling(FakeAdapter(nodes=3))
    assert reply.startswith("# Change Coupling: a.py\n\nNo coupling data found for this file.\n\n\n## Next Steps\n")
    assert "this file may change independently" in reply
    assert "not found" not in coupling(FakeAdapter(nodes=3), include_hints=False)


def test_the_staleness_header_comes_first():
    for adapter in (FakeAdapter(nodes=0), FakeAdapter(nodes=1), FakeAdapter(nodes=1, pairs=[pair("b.py", 0.7)])):
        assert coupling(adapter, "**Stale**", include_hints=False).startswith("**Stale**\n# Change Coupling: a.py\n")


def test_each_coupled_file_is_a_row_with_score_count_and_up_to_three_commits():
    pairs = [pair("b.py", 0.66666, 4, ["c1", "c2", "c3", "c4"]), pair("c.py", 0.25, 1)]
    reply = coupling(FakeAdapter(nodes=1, pairs=pairs), include_hints=False)
    lines = reply.splitlines()
    assert lines[0] == "# Change Coupling: a.py"
    assert "File" in lines[2] and "Score" in lines[2] and "Co-changes" in lines[2] and "Recent Commits" in lines[2]
    assert any("b.py" in row and "0.667" in row and "4" in row and "c1, c2, c3" in row and "c4" not in row for row in lines)
    assert any("c.py" in row and "0.250" in row and row.rstrip(" |").endswith("-") for row in lines)
    assert reply.endswith("\n")  # the table is followed by an empty part
    assert "Next Steps" not in reply


def test_the_hints_judge_by_the_first_pair_the_query_returns():
    high_first = [pair("b.py", 0.9), pair("c.py", 0.1)]
    low_first = [pair("b.py", 0.4), pair("c.py", 0.9)]
    assert "High coupling detected" in coupling(FakeAdapter(nodes=1, pairs=high_first))
    assert "High coupling detected" not in coupling(FakeAdapter(nodes=1, pairs=low_first))
    assert "Run detect_changes" in coupling(FakeAdapter(nodes=1, pairs=low_first))


def test_a_file_not_in_the_graph_gets_the_no_coupling_hints_when_asked():
    reply = coupling(FakeAdapter(nodes=0))
    assert reply.startswith("# Change Coupling: a.py\n\nFile `a.py` not found in the graph.\n\n\n## Next Steps\n")
    assert "this file may change independently" in reply


def test_the_file_is_counted_by_its_exact_path_and_the_scope_reaches_the_coupling_query():
    plain, scoped = FakeAdapter(nodes=1), FakeAdapter(nodes=1)
    coupling(plain, scope=None)
    coupling(scoped, scope="fe")
    assert plain.queries[0] == "MATCH (n:CodeNode) WHERE n.file_path = $fp RETURN count(n)"
    assert plain.params[0] == {"fp": "a.py"}
    assert plain.queries[1] != scoped.queries[1] and len(scoped.params[1]) > len(plain.params[1])


def test_the_table_is_exactly_file_score_count_commits_in_the_order_returned():
    pairs = [pair("b.py", 0.66666, 7, ["c1", "c2", "c3", "c4"]), pair("c.py", 0.25, 0)]
    reply = coupling(FakeAdapter(nodes=1, pairs=pairs), include_hints=False)
    table = format_symbol_table(
        [["b.py", "0.667", "7", "c1, c2, c3"], ["c.py", "0.250", "0", "-"]],
        ["File", "Score", "Co-changes", "Recent Commits"],
    )
    assert reply == "# Change Coupling: a.py\n\n" + table + "\n"


def test_one_coupled_file_gets_the_coupled_hints():
    reply = coupling(FakeAdapter(nodes=1, pairs=[pair("b.py", 0.3)]))
    assert "Run detect_changes" in reply and "may change independently" not in reply


def test_a_pair_listed_both_ways_is_one_row_naming_the_other_file():
    both_ways = [pair("b.py", 0.5), ["b.py", "a.py", 0.5, json.dumps({"co_change_count": 2})]]
    reply = coupling(FakeAdapter(nodes=1, pairs=both_ways), include_hints=False)
    assert reply.count("b.py") == 1 and "| a.py" not in reply
    reversed_only = [["b.py", "a.py", 0.5, json.dumps({"co_change_count": 2})]]  # the file asked about on the right
    reply = coupling(FakeAdapter(nodes=1, pairs=reversed_only), include_hints=False)
    assert reply.count("b.py") == 1 and reply.count("a.py") == 1  # the heading names a.py; the row names b.py
