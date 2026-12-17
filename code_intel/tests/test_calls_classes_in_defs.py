"""A class defined inside a def is its own symbol, and the calls of its methods are theirs.

``def make(): class Fancy(Formatter): def heading(self): return style(...)`` used to put every call of ``heading`` on
``make``: callers of ``style`` named ``make``, not the method that calls it, and ``Formatter.heading`` lost the
override's ``super()`` call. Such a class is now a Class node ``make.Fancy`` that ``make`` defines (``nested_in``
marks it: it is no module-scope name), with Method nodes, and each method is traced as its own scope. It sees the
def's names as a closure does, and ``self`` is the nested class. Its body's own statements are the class's calls,
as a module-level class body's are; ``Fancy(...)`` in the def calls the class and types what it returns.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_pairs

FORMAT = "class Formatter:\n    def heading(self, text):\n        return text\n\n\ndef style(text):\n    return text\n"
FLOW = (
    "from shop.format import Formatter, style\n\n\n"
    "def make(prefix):\n"
    "    class Fancy(Formatter):\n"
    "        kind = style('k')\n\n"
    "        def heading(self, text):\n"
    "            return super().heading(style(prefix + text))\n\n"
    "        def twice(self, text):\n"
    "            return self.heading(text) + self.heading(text)\n\n"
    "    return Fancy()\n\n\n"
    "def other():\n    return Fancy()\n"
)
MAKE, FANCY = "shop/flow.py:make:Function", "shop/flow.py:make.Fancy:Class"
HEADING, TWICE = "shop/flow.py:make.Fancy.heading:Method", "shop/flow.py:make.Fancy.twice:Method"
STYLE, BASE_HEADING = "shop/format.py:style:Function", "shop/format.py:Formatter.heading:Method"


def _graph(tmp_path: Path):
    files = {"shop/__init__.py": "", "shop/format.py": FORMAT, "shop/flow.py": FLOW}
    return build_python_graph(tmp_path, files, dead_code=False)


def test_a_class_inside_a_def_is_a_symbol_of_that_def(tmp_path: Path) -> None:
    graph = _graph(tmp_path)
    fancy = graph.get_node(FANCY)
    assert fancy is not None and (fancy.metadata or {}).get("nested_in") == MAKE
    assert graph.get_node(HEADING) is not None and graph.get_node(TWICE) is not None


def test_its_methods_calls_are_their_own(tmp_path: Path) -> None:
    pairs = call_pairs(_graph(tmp_path))
    assert {(HEADING, STYLE), (HEADING, BASE_HEADING), (TWICE, HEADING)} <= pairs  # a call, super(), self
    assert (MAKE, HEADING) not in pairs and (MAKE, BASE_HEADING) not in pairs


def test_its_body_s_calls_are_the_class_s_and_the_def_calls_the_class(tmp_path: Path) -> None:
    pairs = call_pairs(_graph(tmp_path))
    assert (FANCY, STYLE) in pairs and (MAKE, STYLE) not in pairs  # ``kind = style('k')``
    assert (MAKE, FANCY) in pairs  # ``return Fancy()``


def test_an_instance_of_it_calls_its_methods_and_its_bases(tmp_path: Path) -> None:
    flow = (
        "from shop.format import Formatter\n\n\n"
        "def show():\n"
        "    class Plain(Formatter):\n"
        "        @classmethod\n        def make(cls):\n            return cls()\n\n"
        "        def twice(self, text):\n            return text\n\n"
        "    out = Plain()\n"
        "    made = Plain.make()\n"
        "    return out.twice(made.heading('x'))\n"
    )
    files = {"shop/__init__.py": "", "shop/format.py": FORMAT, "shop/flow.py": flow}
    pairs = call_pairs(build_python_graph(tmp_path, files, dead_code=False))
    show, plain = "shop/flow.py:show:Function", "shop/flow.py:show.Plain"
    assert {(show, f"{plain}.twice:Method"), (show, f"{plain}.make:Method"), (show, BASE_HEADING)} <= pairs


def test_its_owner_keeps_it_alive_and_impact_on_it_names_the_owner(tmp_path: Path) -> None:
    from code_intel.db import KuzuAdapter
    from code_intel.mcp.tools.impact import _batch_bfs

    flow = (
        "def make_formatter():\n"
        "    class Plain:\n        def heading(self, text):\n            return text\n\n"
        "    return 1\n"
    )
    main = "from shop.flow import make_formatter\n\nmake_formatter()\n"
    graph = build_python_graph(tmp_path / "repo", {"shop/__init__.py": "", "shop/flow.py": flow, "shop/main.py": main}, dead_code=True)
    plain = graph.get_node("shop/flow.py:make_formatter.Plain:Class")
    # as alive as its owner, as before it was a node (a nested def its owner never reads is judged on its own:
    # test_dead_code_unused_nested.py)
    assert plain is not None and (plain.metadata or {}).get("dead_status") == "alive", plain
    adapter = KuzuAdapter(tmp_path / "impact.db")
    adapter.init_db()
    adapter.bulk_load(graph)
    affected = {s["id"]: s for syms in _batch_bfs(adapter, plain.id, max_depth=2).values() for s in syms}
    assert affected["shop/flow.py:make_formatter:Function"]["via"] == "DEFINES"


def test_the_class_name_is_local_to_its_def(tmp_path: Path) -> None:
    assert not {t for s, t in call_pairs(_graph(tmp_path)) if s == "shop/flow.py:other:Function"}
