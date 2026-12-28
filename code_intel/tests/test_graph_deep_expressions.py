"""One deeply nested expression never stops a build.

A generated table or a sum of thousands of terms nests thousands of tree nodes deep. The call walkers use an explicit
stack, so the file's calls are still found; a phase that still recurses (name reads, a helper of the call tracer)
leaves that one file without its facts, counts it in a warning, and the build goes on.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from tree_sitter import Node, Parser

from code_intel.tests.graph_fixture import build_python_graph, call_pairs

DEEP_SUM = " + ".join(["1"] * 3000)
HELPER = "def helper():\n    return 1\n"


def test_deep_module_expression_keeps_the_build_and_the_file_calls(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "app/helpers.py": HELPER,
            "app/deep.py": f"from app.helpers import helper\n\nX = {DEEP_SUM}\n\n\ndef deep_fn():\n    return helper()\n",
        },
        dead_code=False,
    )
    assert ("app/deep.py:deep_fn:Function", "app/helpers.py:helper:Function") in call_pairs(graph)


def test_deep_expression_inside_a_function_keeps_its_calls(tmp_path: Path) -> None:
    terms = " + ".join(["helper()"] * 1500)
    graph = build_python_graph(
        tmp_path,
        {"app/helpers.py": HELPER, "app/inner.py": f"from app.helpers import helper\n\n\ndef f():\n    y = {terms}\n    return y\n"},
        dead_code=False,
    )
    assert ("app/inner.py:f:Function", "app/helpers.py:helper:Function") in call_pairs(graph)


def test_walkers_keep_the_recursive_pre_order() -> None:
    from code_intel.graph import KnowledgeGraph
    from pipeline.call_tracer import PY_LANGUAGE, _Found, _Named, _walk_for_calls, _walk_scope_statement

    tree = Parser(PY_LANGUAGE).parse(b"a(b(c()), d())\n")
    statement = tree.root_node.children[0]
    nothing = _Named(frozenset(), frozenset())
    in_body = _Found(nothing)
    _walk_for_calls(statement, in_body, "src", "m.py", None)
    at_module = _Found(nothing)
    _walk_scope_statement(statement, at_module, "m.py", "m.py:m.py:File", KnowledgeGraph(), None, None)
    for out in (in_body, at_module):
        assert [r.call_name for r in out if not r.as_value] == ["a", "b", "c", "d"]


@pytest.mark.parametrize(
    ("code", "read"),
    [
        ("class Cart(Base[T], lib.Other, make(x), metaclass=M): ...\n", {"Base": "base", "T": "", "Other": "base", "x": "", "M": ""}),
        (
            "total: Annotated[Optional[Order], Query(LIMIT)] = START\n",
            {"Annotated": "type", "Optional": "type", "Order": "type", "LIMIT": "", "START": ""},
        ),
        ("TEXT = " + " + ".join(["NAME"] * 5_000) + "\n", {"NAME": ""}),
    ],
    ids=["a class", "a written type", "a long sum"],
)
def test_a_walk_hands_down_what_it_stands_in(code: str, read: dict[str, str]) -> None:
    """A climb from each name of the sum goes through all of it, and each step of it searches from the top of the file."""
    from pipeline.call_tracer import PY_LANGUAGE, _Stands

    [statement] = Parser(PY_LANGUAGE).parse(code.encode()).root_node.children
    start = statement.child_by_field_name("superclasses") or statement  # a header is walked from what it holds
    stack, stands, found = [start], _Stands(start), dict[str, set[str]]()
    while stack:
        node = stack.pop()
        inside = stands.enter(node, node.type)
        if node.type == "identifier":
            found.setdefault((node.text or b"").decode(), set()).add(inside)
        stack.extend(reversed(node.children))
    assert {name: found[name] for name in read} == {name: {inside} for name, inside in read.items()}


class _NoWayUp:
    """A tree node that cannot be asked for its parent, which tree-sitter finds from the file's root each time."""

    def __init__(self, node: Node) -> None:
        self.type, self.id, self.start_byte, self.end_byte = node.type, node.id, node.start_byte, node.end_byte


def test_the_nodes_of_a_scope_are_found_without_climbing_from_each() -> None:
    """In code nested d levels deep one climb costs d searches from the root: cpython's test_traceback.py has 800."""
    from pipeline.call_tracer import _LOCAL_BINDING_FENCES, _LOCAL_BINDING_TYPES, PY_LANGUAGE, _own_nodes, _scope_nodes

    source = b"a = 1\nif a:\n  b = 2\n  def f():\n    c = 3\n    def g(): d = 4\n    e = 5\nh = [i for i in (j := [a])]\nk = 6\n"
    root = Parser(PY_LANGUAGE).parse(source).root_node
    read = tuple(sorted({*_LOCAL_BINDING_TYPES, *_LOCAL_BINDING_FENCES}))
    found = [_NoWayUp(node) for node in _scope_nodes(root, read)]
    own = _own_nodes(root, _LOCAL_BINDING_TYPES, _LOCAL_BINDING_FENCES, found)
    assert [(n.type, source[n.start_byte : n.end_byte].split()[0]) for n in own] == [
        ("assignment", b"a"),
        ("assignment", b"b"),
        ("function_definition", b"def"),
        ("assignment", b"h"),
        ("assignment", b"k"),
    ]


def test_a_file_too_deep_for_a_tracer_helper_is_skipped_and_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    import pipeline.call_tracer as tracer
    from pipeline._call_tracing import bindings, resolver_names, resolver_returns, walk

    real = tracer._collect_receiver_hints

    def too_deep_for_one_file(root: Any, *args: Any, **kwargs: Any) -> Any:
        if b"TOO_DEEP" in root.text:
            raise RecursionError
        return real(root, *args, **kwargs)

    monkeypatch.setattr(bindings, "_collect_receiver_hints", too_deep_for_one_file)
    monkeypatch.setattr(resolver_names, "_collect_receiver_hints", too_deep_for_one_file)
    monkeypatch.setattr(resolver_returns, "_collect_receiver_hints", too_deep_for_one_file)
    monkeypatch.setattr(walk, "_collect_receiver_hints", too_deep_for_one_file)
    with caplog.at_level(logging.WARNING, logger="pipeline.call_tracer"):
        graph = build_python_graph(
            tmp_path,
            {
                "app/helpers.py": HELPER,
                "app/bad.py": "from app.helpers import helper\n\nTOO_DEEP = 1\n\n\ndef g():\n    return helper()\n",
                "app/good.py": "from app.helpers import helper\n\n\ndef h():\n    return helper()\n",
            },
            dead_code=False,
        )
    pairs = call_pairs(graph)
    assert ("app/good.py:h:Function", "app/helpers.py:helper:Function") in pairs
    assert not any(src.startswith("app/bad.py") for src, _ in pairs)
    assert "1 file(s) nested too deeply" in caplog.text


def test_a_file_too_deep_for_name_reads_is_read_conservatively(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    deep_src = f"import json\nimport os\n\nX = {DEEP_SUM}\nY = os.sep\n__all__ = ['Y']\n"
    with caplog.at_level(logging.WARNING, logger="pipeline.references"):
        graph = build_python_graph(
            tmp_path, {"app/deep.py": deep_src, "app/plain.py": "import json\nimport os\n\nY = os.sep\n"}, dead_code=False
        )
    deep, plain = graph.get_node("app/deep.py:deep.py:File"), graph.get_node("app/plain.py:plain.py:File")
    assert deep is not None and plain is not None
    meta, plain_meta = deep.metadata or {}, plain.metadata or {}
    # every identifier is a read (a superset: `json` is never read, and still counts), and nothing is claimed unread
    assert {"json", "os", "sep", "X", "Y"} <= set(meta["name_reads"])
    assert meta["name_reads"]["os"] == [2, 5]
    assert "unread_imports" not in meta and "unread_nested" not in meta
    assert meta["dunder_all"] == ["Y"]
    # the plain file is read exactly, as before: its unread `json` import is claimed
    assert "json" not in plain_meta["name_reads"] and plain_meta["unread_imports"]
    assert "1 file(s) nested too deeply" in caplog.text


MAIN = (
    "from app.dispatch import dispatch\nfrom app.visitor import V\n\n\n"
    "def main():\n    return dispatch(), V().run('a'), V().any('b')\n\n\nif __name__ == '__main__':\n    main()\n"
)
DISPATCH = (
    "from app import handlers\n\n{deep}\n\ndef dispatch(name='go'):\n"
    "    return getattr(handlers, 'on_create')(), getattr(handlers, 'cmd_' + name)()\n"
)
VISITOR = (
    "{deep}\n\nclass V:\n    def visit_a(self):\n        return 1\n\n    def handle_b(self):\n        return 2\n\n"
    "    def run(self, kind):\n        return getattr(self, 'visit_' + kind)()\n\n"
    "    def any(self, name):\n        return getattr(self, name)()\n"
)


@pytest.mark.parametrize("deep", [False, True], ids=["plain", "deep_reader"])
def test_string_reads_keep_their_targets_alive_in_a_deep_reader(tmp_path: Path, deep: bool) -> None:
    """A symbol reached only through a string read (a getattr name, a getattr prefix on a module or on self, a computed
    getattr on self) stays alive whether or not its reader file is too deep for name reads."""
    from code_intel.tests.graph_fixture import dead_status

    d = f"X = {DEEP_SUM}\n" if deep else ""
    graph = build_python_graph(
        tmp_path,
        {
            "app/__init__.py": "",
            "app/main.py": MAIN,
            "app/handlers.py": "def on_create():\n    return 1\n\n\ndef cmd_go():\n    return 2\n",
            "app/dispatch.py": DISPATCH.format(deep=d),
            "app/visitor.py": VISITOR.format(deep=d),
        },
    )
    for node_id in (
        "app/handlers.py:on_create:Function",
        "app/handlers.py:cmd_go:Function",
        "app/visitor.py:V.visit_a:Method",
        "app/visitor.py:V.handle_b:Method",
    ):
        assert dead_status(graph, node_id) not in (None, "dead"), node_id
