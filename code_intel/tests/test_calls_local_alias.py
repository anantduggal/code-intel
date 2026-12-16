"""A call through a local alias of a method (``combine = Style.combine; combine()``) resolves to that method."""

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
