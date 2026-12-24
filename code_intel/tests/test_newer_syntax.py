"""A project in the syntax of a newer Python than the one that code-intel runs on is read like any other."""

from __future__ import annotations

import ast
import functools
import sys
from pathlib import Path

import pytest
import tree_sitter_python
from tree_sitter import Language, Parser

from code_intel.graph import KnowledgeGraph
from code_intel.tests.graph_fixture import build_graph
from pipeline import py_recover
from pipeline.parse_cache import cached_parse
from pipeline.py_newer_syntax import in_older_syntax
from pipeline.source import python_tree

NEWER = {
    "a type statement": "type Reply = Order | Item\nLIMIT = 3\n",
    "one with a variable": "type Many[T, *Ts] = list[T]\nLIMIT = 3\n",
    "after a colon": "if LIMIT: type Reply = Order\n",
    "a function with a variable": "def first[T: int](xs: list[T]) -> T:\n    return xs[0]\n",
    "over several lines": "async def first[\n    T,\n](xs: list[T]) -> T:\n    return LIMIT\n",
    "a class with a variable": "class Box[T](Base):\n    def get[S](self, x: S) -> T: ...\n",
}
#: Python 3.12 lets them stand, and no version refuses them when asked to read as an older one does
QUOTES = {
    "the same quotes inside": 'x = f"{row["a"]}", LIMIT\n',
    "one in another": 'x = f"{f"{row["a"]}"}", LIMIT\n',
    "over several lines": 'x = f"""a\n{row["b"]}\n""", LIMIT\n',
}


def _names(tree: ast.Module) -> set[tuple[str, int, int]]:
    return {(n.id, n.lineno, n.col_offset) for n in ast.walk(tree) if isinstance(n, ast.Name)}


@pytest.fixture
def _older(monkeypatch: pytest.MonkeyPatch) -> None:
    """Python's parser as that of 3.11."""
    monkeypatch.setattr(ast, "parse", functools.partial(ast.parse, feature_version=(3, 11)))


@pytest.mark.parametrize("source", NEWER.values(), ids=NEWER)
def test_each_name_stays_where_it_is(source: str, _older: None) -> None:
    with pytest.raises(SyntaxError):
        ast.parse(source)
    found = {name for name in _names(python_tree(source)) if name[0] in ("LIMIT", "Order", "Item", "Base", "xs")}
    lines = source.splitlines()
    assert found and all(lines[line - 1][column:].startswith(name) for name, line, column in found)


@pytest.mark.parametrize("source", QUOTES.values(), ids=QUOTES)
def test_a_string_with_the_quotes_of_the_string_around_it(source: str) -> None:
    older = in_older_syntax(source.encode())
    assert older is not None and len(older) == len(source) and older.count(b"\n") == source.count("\n")
    assert _names(ast.parse(older)) == {n for n in _names(ast.parse(source)) if n[0] != "row"} if sys.version_info >= (3, 12) else True
    assert "LIMIT" in {name for name, *_ in _names(ast.parse(older))}


def test_what_no_python_reads_is_still_a_fault() -> None:
    for source in ("type = = 3\n", "x = (\n", "print 'a'\n"):
        with pytest.raises(SyntaxError):
            python_tree(source)


@pytest.mark.parametrize(
    "source", [b"def kept(): ...\n\n\ndef asked_once(:\n", b"##\n# Host Database\n##\n127.0.0.1\tlocalhost\n::1  localhost\n"]
)
def test_a_file_that_no_python_reads_is_asked_for_once(monkeypatch: pytest.MonkeyPatch, source: bytes) -> None:
    """Whether a newer Python reads it was asked of the parser that repairs, and that one asks whether Python reads it, until the stack was
    full: 125 times for each such file."""
    asked: list[object] = []
    real = ast.parse
    monkeypatch.setattr(ast, "parse", lambda *args, **options: asked.append(args) or real(*args, **options))
    monkeypatch.setattr(py_recover, "_MEMO", {})
    assert cached_parse(Parser(Language(tree_sitter_python.language())), source).root_node.has_error
    assert len(asked) == 1


def test_a_repair_that_needs_itself_is_told_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """Not at the end of the stack, where it was taken for a fault of the file."""
    monkeypatch.setattr(py_recover, "_MEMO", {})
    monkeypatch.setattr(py_recover, "python_tree", lambda source: py_recover.recover(source))
    for _ in range(2):
        with pytest.raises(RuntimeError, match="its own repair is needed") as told:
            py_recover.recover(b"def broken(:\n")
        assert not isinstance(told.value, RecursionError)


FILES = {
    "pkg/__init__.py": "",
    "pkg/kinds.py": "from pkg.more import Reply\n\ntype Late = int\n\n\ndef first[T](xs: list[T]) -> T: ...\n",
    "pkg/more.py": "class Extra: ...\n\n\nReply = Extra | None\n",
    "app.py": "from pkg.kinds import Reply\n\n\ndef use(x: Reply): ...\n",
}


def test_an_older_python_gives_the_same_graph(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Before, ``use`` had a link to a module ``Reply`` that exists nowhere."""

    def links(graph: KnowledgeGraph) -> set[tuple[str, str, str, float]]:
        return {(e.source_id, e.target_id, e.type.value, e.confidence) for e in graph.iter_edges()}

    now = links(build_graph(tmp_path / "now", FILES))
    monkeypatch.setattr(ast, "parse", functools.partial(ast.parse, feature_version=(3, 11)))
    assert links(build_graph(tmp_path / "older", FILES)) == now
    assert ("app.py:use:Function", "pkg/more.py:Reply:Constant", "USES_TYPE", 1.0) in now
