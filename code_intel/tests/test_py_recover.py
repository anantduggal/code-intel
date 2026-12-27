"""A Python file CPython parses is never dropped because tree-sitter-python cannot (pipeline/py_recover.py).

tree-sitter-python 0.25 rejects a starred bracketed atom in a bare tuple, and its error recovery swallowed the
statements after it, so the build dropped the whole file. Now the file is read with only the statements tree-sitter
cannot parse edited, keeping every byte position, and the edits are recorded on the file's node. A file CPython
rejects too is still left out, and the review says CPython's own error.
"""

from __future__ import annotations

import ast
import textwrap

import pytest
from tree_sitter import Parser

from code_intel.constants import EdgeType, NodeKind
from code_intel.review import flows
from pipeline.build import build_languages, legacy_plans
from pipeline.languages import load_plugins
from pipeline.parse_cache import cached_parse, parse_session
from pipeline.parser import PY_LANGUAGE, UNPARSABLE, parse_tree, skip_reason
from pipeline.py_recover import Gap, _edit, _Statements, recover

ONE_LINERS = [  # each one CPython parses and tree-sitter-python 0.25 rejects
    "a = 1, *[x for x in y]\n",
    "a = 1, *(y)\n",
    "def f():\n    return 1, *[x for x in y]\n",
]

WHOLE = textwrap.dedent(
    """\
    import os


    def helper():
        return os.getcwd()


    PAIRS = 1, *[helper() for _ in range(2)]


    class Shop:
        @staticmethod
        def total(items):
            return len(items), *[price(i) for i in items]


    def price(item):
        return helper()
    """
)


def _raw_error(source: str) -> bool:
    return Parser(PY_LANGUAGE).parse(source.encode()).root_node.has_error


@pytest.mark.parametrize("source", ONE_LINERS)
def test_a_starred_atom_in_a_bare_tuple_is_read_with_only_its_star_edited(source):
    assert _raw_error(source)  # the grammar gap this guards
    r = recover(source.encode())
    assert r.cause is None and r.source is not None
    assert len(r.source) == len(source.encode())  # every byte keeps its position
    assert [i for i, (a, b) in enumerate(zip(source.encode(), r.source)) if a != b] == [source.index("*")]
    assert not parse_tree(source.encode()).root_node.has_error
    assert skip_reason("m.py", parse_tree(source.encode())) is None
    line = source.count("\n", 0, source.index("*")) + 1
    assert r.gaps == (Gap(line, line, "unstarred"),)


def test_a_whole_file_keeps_every_symbol_and_call_and_records_its_gaps(git_repo):
    assert _raw_error(WHOLE)
    repo = git_repo("shop")
    repo.write("shop/cart.py", WHOLE)
    repo.commit("init")
    graph = build_languages(legacy_plans(repo.path, None, load_plugins(), disabled=set())).graph
    names = {n.qualified_name for n in graph.iter_nodes() if n.file_path == "shop/cart.py" and n.kind != NodeKind.FILE}
    assert {"shop.cart:helper", "shop.cart:PAIRS", "shop.cart:Shop", "shop.cart:Shop.total", "shop.cart:price"} <= names
    name = lambda nid: getattr(graph.get_node(nid), "qualified_name", None) or nid  # noqa: E731 (a File node has none)
    named = {(name(e.source_id), name(e.target_id)) for e in graph.iter_edges() if e.type == EdgeType.CALLS}
    assert ("shop.cart:Shop.total", "shop.cart:price") in named  # the call inside a starred comprehension
    assert ("shop.cart:price", "shop.cart:helper") in named  # a function after both gaps
    assert any(b == "shop.cart:helper" for a, b in named if a.endswith(":File"))  # the module-level starred call
    [file_node] = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path == "shop/cart.py"]
    assert (file_node.metadata or {}).get("parse_gaps") == [[8, 8, "unstarred"], [14, 14, "unstarred"]]


@pytest.mark.parametrize("encoding", ("utf-8", "latin-1", "cp1252"))
def test_review_keeps_python_names_and_calls_in_the_declared_encoding(git_repo, encoding):
    repo = git_repo("encoded")
    source = f"# coding: {encoding}\ndef grün():\n    return 1\n\n\ndef caller():\n    return 'é', grün()\n"
    (repo.path / "encoded.py").write_bytes(source.encode(encoding))
    repo.write("other.py", "VALUE = 1\n")
    repo.commit("base")
    repo.write("other.py", "VALUE = 2\n")
    repo.commit("head")

    with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
        assert report.context is not None
        index = report.context.hix
        assert "encoded.py:grün:Function" in index.nodes
        calls = [edge for edge in index.outgoing["encoded.py:caller:Function"] if edge.type == EdgeType.CALLS]
        assert [(edge.target_id, (edge.metadata or {})["call_at"]) for edge in calls] == [
            ("encoded.py:grün:Function", [7, 16]),
        ]


def test_a_file_cpython_rejects_is_still_left_out_and_says_why():
    source = b"def f(:\n    pass\n"
    tree = parse_tree(source)
    assert tree.root_node.has_error and skip_reason("m.py", tree) == UNPARSABLE
    r = recover(source)
    assert r.source is None and r.gaps == ()
    assert r.cause is not None and r.cause.startswith("CPython rejects it too: SyntaxError: ")


def test_every_stage_reads_the_recovered_tree_through_the_shared_cache():
    source = ONE_LINERS[2].encode()
    assert not cached_parse(Parser(PY_LANGUAGE), source).root_node.has_error  # outside a session
    with parse_session():
        assert not cached_parse(Parser(PY_LANGUAGE), source).root_node.has_error


def _apply(source: str, how: str, pick=lambda stmts: stmts[0]) -> tuple[bool, str]:
    statements = _Statements(ast.parse(source))
    stmt = pick([s for _, _, s in statements.spans])
    text = bytearray(source.encode())
    return _edit(text, stmt, how, statements), text.decode()


def test_a_header_becomes_if_0_and_its_body_stays_in_place():
    source = "with open(a) as f, open(b) as g:\n    use(f, g)\n"
    ok, out = _apply(source, "header")
    assert ok and out == "if 0:" + " " * (len("with open(a) as f, open(b) as g:") - 5) + "\n    use(f, g)\n"
    assert not _apply("x = 1\n", "header")[0]  # only for/while/with headers


def test_a_blanked_statement_keeps_its_line_breaks_and_takes_its_decorators():
    source = "@register(\n    'k')\ndef f():\n    return 1\nnext_line()\n"
    ok, out = _apply(source, "blanked")
    assert ok and out.split("\n") == ["0" + " " * 9, " " * 8, " " * 8, " " * 12, "next_line()", ""]
    assert not _raw_error(out)
