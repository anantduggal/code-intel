"""Full-file searches for symbols, public statements, fields and calls."""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import pytest
from tree_sitter import Node, QueryCursor

from code_intel.tests.graph_fixture import build_graph, write_repo
from pipeline import ts_fields, ts_parser, ts_recover, ts_shown
from pipeline.parse_cache import parse_session, typescript_files, with_parse_session
from pipeline.syntax_search import captures
from pipeline.ts_file_walker import walk_ts_repo

FILES = {
    "a.js": "export function f(x) { Object.assign(x, {a: 1}); x.p = 2 }",
    "b.ts": "export class B { x = 1; show() { this.x += 1 } }",
    "c.tsx": "export const View = (p: B) => <div>{p.x}</div>",
    "empty.ts": "// no declarations",
    "broken.ts": "function g(a { return [x; } @@@",
    "dense.ts": "\n".join(f"export class C{i} {{ x = {i}; update() {{ this.x += 1 }} }}" for i in range(1000)),
}


def test_one_full_search_per_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: Counter[Node] = Counter()
    sites: Counter[str] = Counter()
    original = QueryCursor.captures

    def count(cursor: QueryCursor, root: Node) -> dict[str, list[Node]]:
        site = sys._getframe(2).f_code.co_name
        if site in {"found_in", "_found_in", "fields_of", "marked", "file_captures"}:
            calls[root] += 1
            sites[site] += 1
        return original(cursor, root)

    monkeypatch.setattr(QueryCursor, "captures", count)
    build_graph(tmp_path, FILES)
    assert sites == {"file_captures": len(FILES)}
    assert list(calls.values()) == [1] * len(FILES)


@pytest.mark.parametrize("name", FILES)
@pytest.mark.parametrize("typed", [False, True])
def test_all_four_searches_keep_capture_and_node_order(name: str, typed: bool) -> None:
    tree = ts_parser.parse_file(name, FILES[name].encode()).tree
    if name == "broken.ts":
        assert tree.root_node.has_error
    language = tree.language
    queries = (
        ts_parser._file_query(language, True, typed),
        ts_shown._query(language),
        ts_fields._query(language),
        ts_recover._marked_query(language),
    )
    result = ts_parser.file_captures(tree, typed)
    for i in (3, 1, 0, 2, 3):
        expected = captures(queries[i], tree.root_node)
        assert list(result[i].items()) == list(expected.items())


@pytest.mark.parametrize("interrupted", [False, True])
def test_only_the_session_keeps_the_tracers_part(tmp_path: Path, interrupted: bool) -> None:
    root = write_repo(tmp_path, {"b.ts": FILES["b.ts"]})
    graph = walk_ts_repo(root)
    try:
        with parse_session() as session:
            ts_parser.parse_ts_repo(graph, root)
            ((parsed, marks),) = session.typescript.values()
            assert marks == ts_recover.marked(parsed.tree)
            if interrupted:
                raise InterruptedError
    except InterruptedError:
        assert interrupted
    assert not session.typescript
    assert typescript_files() is None
    ts_parser.parse_ts_repo(graph, root)
    assert typescript_files() is None


def test_same_path_replaced_with_another_tree(tmp_path: Path) -> None:
    root = write_repo(tmp_path, {"b.ts": FILES["b.ts"]})
    with parse_session() as session:
        ts_parser.parse_ts_repo(walk_ts_repo(root), root)
        ((first, old),) = session.typescript.values()
        assert old["assigned"]
        (root / "b.ts").write_text(FILES["empty.ts"])
        ts_parser.parse_ts_repo(walk_ts_repo(root), root)
        ((second, new),) = session.typescript.values()
        assert second.tree is not first.tree and not new


def test_interrupted_build_inside_a_callers_session(tmp_path: Path) -> None:
    outer = write_repo(tmp_path / "outer", {"b.ts": FILES["b.ts"]})
    inner = write_repo(tmp_path / "inner", {"b.ts": FILES["empty.ts"]})

    @with_parse_session
    def build() -> None:
        ts_parser.parse_ts_repo(walk_ts_repo(inner), inner)
        raise InterruptedError

    with parse_session() as session:
        ts_parser.parse_ts_repo(walk_ts_repo(outer), outer)
        saved = dict(session.typescript)
        with pytest.raises(InterruptedError):
            build()
        assert saved and session.typescript == saved
