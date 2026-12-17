"""A call through a local alias resolves to what the alias names.

The alias may name a method (``combine = Style.combine; combine()``) or a function (``_len = cell_len; _len(w)``,
``show = fmt; show(r)`` for a nested ``fmt``). A name bound once to a parameter or other value is not a function
alias, and a call through it is never matched by name. A name rebound in a nested block may hold either value; one
rebound in the same block holds the later one.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_edge, call_pairs

STYLE = (
    "class Style:\n"
    "    @classmethod\n"
    "    def combine(cls, styles):\n"
    "        return styles\n"
)
CONSOLE = (
    "class Console:\n"
    "    def get_style(self, name):\n"
    "        return name\n"
)


def test_alias_of_a_classmethod_on_an_imported_class(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/style.py": STYLE,
            "shop/report.py": (
                "from shop.style import Style\n"
                "\n\n"
                "def render(rows):\n"
                "    combine = Style.combine\n"
                "    return [combine(row) for row in rows]\n"
            ),
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/report.py:render:Function", "shop/style.py:Style.combine:Method")
    assert edge is not None
    assert edge.metadata["via_alias"] == "combine"
    assert edge.confidence == 1.0


def test_alias_of_a_self_method(tmp_path: Path) -> None:
    # Aliases of methods on annotated parameters (``console: Console``) resolve once receiver
    # typing covers annotated parameters; the alias mechanism itself is exercised here via self.
    graph = build_python_graph(
        tmp_path,
        {
            "shop/console.py": (
                "class Console:\n"
                "    def get_style(self, name):\n"
                "        return name\n"
                "\n"
                "    def render(self, names):\n"
                "        get_style = self.get_style\n"
                "        return [get_style(n) for n in names]\n"
            ),
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/console.py:Console.render:Method", "shop/console.py:Console.get_style:Method")
    assert edge is not None
    assert edge.metadata["via_alias"] == "get_style"


def test_a_reassigned_name_is_not_treated_as_an_alias(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/console.py": CONSOLE,
            "shop/tree.py": (
                "from shop.console import Console\n"
                "\n\n"
                "def draw(console: Console, other):\n"
                "    get_style = console.get_style\n"
                "    get_style = other\n"
                "    return get_style('bold')\n"
            ),
        },
        dead_code=False,
    )
    assert "shop/console.py:Console.get_style:Method" not in {t for _, t in call_pairs(graph)}


def test_alias_of_an_attribute_on_an_untyped_local_creates_no_edge(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/text.py": "class Text:\n    def append_text(self, other):\n        return other\n",
            "shop/render.py": (
                "def render(parts):\n"
                "    out = []\n"
                "    append_text = out.append\n"
                "    for part in parts:\n"
                "        append_text(part)\n"
                "    return out\n"
            ),
        },
        dead_code=False,
    )
    assert "shop/text.py:Text.append_text:Method" not in {t for _, t in call_pairs(graph)}


def test_alias_of_an_imported_function(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/cells.py": "def cell_len(text):\n    return len(text)\n",
            "shop/wrap.py": (
                "from shop.cells import cell_len\n\n\n"
                "def measure(words):\n    _len = cell_len\n    return [_len(word) for word in words]\n"
            ),
        },
        dead_code=False,
    )
    edge = call_edge(graph, "shop/wrap.py:measure:Function", "shop/cells.py:cell_len:Function")
    assert edge is not None
    assert edge.metadata["via_alias"] == "_len"


def test_alias_of_a_nested_def(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/report.py": (
                "def render(rows):\n    def fmt(row):\n        return str(row)\n\n"
                "    show = fmt\n    return [show(row) for row in rows]\n"
            ),
        },
        dead_code=False,
    )
    assert call_edge(graph, "shop/report.py:render:Function", "shop/report.py:render.fmt:Function") is not None


def test_a_name_bound_to_a_parameter_is_not_matched_by_name(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/hooks.py": "def callback(row):\n    return row\n",
            "shop/report.py": "def apply(callback, rows):\n    f = callback\n    return [f(row) for row in rows]\n",
        },
        dead_code=False,
    )
    assert not [p for p in call_pairs(graph) if p[0] == "shop/report.py:apply:Function"]


def test_a_name_rebound_in_a_branch_may_call_either_value(tmp_path: Path) -> None:
    # ``append = emit`` then ``if wrap: append = boxed``: a call through ``append`` runs one or the other
    graph = build_python_graph(
        tmp_path,
        {
            "shop/report.py": (
                "def emit(row):\n    return row\n\n\n"
                "def render(rows, wrap):\n"
                "    append = emit\n"
                "    if wrap:\n"
                "        def boxed(row):\n            return [row]\n\n"
                "        append = boxed\n"
                "    return [append(row) for row in rows]\n"
            ),
        },
        dead_code=False,
    )
    callees = {t for s, t in call_pairs(graph) if s == "shop/report.py:render:Function"}
    assert {"shop/report.py:emit:Function", "shop/report.py:render.boxed:Function"} <= callees


def test_a_later_binding_in_the_same_block_replaces_the_earlier(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "shop/report.py": (
                "def emit(row):\n    return row\n\n\n"
                "def keep(row):\n    return row\n\n\n"
                "def render(rows):\n    show = emit\n    show = keep\n    return [show(row) for row in rows]\n"
            ),
        },
        dead_code=False,
    )
    callees = {t for s, t in call_pairs(graph) if s == "shop/report.py:render:Function"}
    assert "shop/report.py:keep:Function" in callees
    assert "shop/report.py:emit:Function" not in callees
