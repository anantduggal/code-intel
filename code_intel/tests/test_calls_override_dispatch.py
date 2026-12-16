"""A call to a base method also reaches its in-repo overrides when the receiver's type is declared, not exact:
``self.m()`` / ``cls.m()`` (any subclass of the enclosing class) and annotated receivers. Constructor-typed
receivers are exact (no dispatch); dunders never dispatch."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph

WIDGETS = (
    "class Widget:\n"
    "    def render(self):\n"
    "        return 1\n"
    "\n"
    "    def show(self):\n"
    "        return self.render()\n"
    "\n"
    "    def __str__(self):\n"
    "        return 'w'\n"
    "\n"
    "    def label(self):\n"
    "        return str(self)\n"
    "\n\n"
    "class FancyWidget(Widget):\n"
    "    def render(self):\n"
    "        return 2\n"
    "\n"
    "    def __str__(self):\n"
    "        return 'f'\n"
    "\n\n"
    "class GlowWidget(FancyWidget):\n"
    "    def render(self):\n"
    "        return 3\n"
    "\n\n"
    "class PlainBox:\n"
    "    def render(self):\n"
    "        return 0\n"
)

BASE = "shop/widgets.py:Widget.render:Method"
FANCY = "shop/widgets.py:FancyWidget.render:Method"
GLOW = "shop/widgets.py:GlowWidget.render:Method"


def _edges(graph, caller: str) -> dict[str, str | None]:
    return {
        e.target_id: (e.metadata or {}).get("resolution_tier") for e in graph.iter_edges() if e.type == "CALLS" and e.source_id == caller
    }


def test_self_call_reaches_overrides_in_every_descendant(tmp_path: Path) -> None:
    g = build_python_graph(tmp_path, {"shop/widgets.py": WIDGETS}, dead_code=False)
    got = _edges(g, "shop/widgets.py:Widget.show:Method")
    assert got[BASE] == "receiver_method"
    assert got[FANCY] == got[GLOW] == "override_dispatch"
    assert "shop/widgets.py:PlainBox.render:Method" not in got  # same name, unrelated class


def test_declared_receivers_dispatch_and_exact_ones_do_not(tmp_path: Path) -> None:
    g = build_python_graph(
        tmp_path,
        {
            "shop/widgets.py": WIDGETS,
            "shop/page.py": (
                "from shop.widgets import FancyWidget, Widget\n\n\n"
                "def draw(w: Widget):\n"
                "    return w.render()\n"
                "\n\n"
                "def draw_fancy(w: FancyWidget):\n"
                "    return w.render()\n"
                "\n\n"
                "def draw_new():\n"
                "    w = Widget()\n"
                "    return w.render()\n"
            ),
        },
        dead_code=False,
    )
    assert set(_edges(g, "shop/page.py:draw:Function")) == {BASE, FANCY, GLOW}
    assert set(_edges(g, "shop/page.py:draw_fancy:Function")) == {FANCY, GLOW}  # not up to the base
    assert set(_edges(g, "shop/page.py:draw_new:Function")) == {"shop/widgets.py:Widget:Class", BASE}


def test_an_override_reached_only_by_dispatch_is_not_dead(tmp_path: Path) -> None:
    g = build_python_graph(
        tmp_path,
        {"shop/widgets.py": WIDGETS, "shop/main.py": ("from shop.widgets import GlowWidget\n\nGlowWidget().show()\n")},
        dead_code=True,
    )
    node = g.get_node(GLOW)
    assert node is not None and (node.metadata or {}).get("dead_code_status") != "dead"


def test_incremental_adds_dispatch_to_an_override_in_another_file(tmp_path: Path) -> None:
    """The override lands in a file that the caller's file never references: a whole-graph pass is needed."""
    from code_intel.tests.differential import run_replay

    def add_base(repo) -> None:
        repo.write("shop/widgets.py", WIDGETS)

    def add_override_elsewhere(repo) -> None:
        repo.write(
            "shop/promo.py", ("from shop.widgets import Widget\n\n\nclass PromoWidget(Widget):\n    def render(self):\n        return 9\n")
        )

    def calls(keys):
        return {k for k in keys if k[2] == "CALLS"}

    for step in run_replay(tmp_path, [("base", add_base), ("override elsewhere", add_override_elsewhere)]):
        assert not calls(step.diff.missing_edges) and not calls(step.diff.stale_edges), step.name
    pairs = {(e.source_id, e.target_id) for e in step.incremental.iter_edges() if e.type == "CALLS"}
    assert ("shop/widgets.py:Widget.show:Method", "shop/promo.py:PromoWidget.render:Method") in pairs


def test_a_subscripted_generic_base_is_the_in_repo_class(tmp_path: Path) -> None:
    g = build_python_graph(
        tmp_path,
        {
            "shop/forms.py": (
                "from typing import Generic, TypeVar\n\n"
                "T = TypeVar('T')\n\n\n"
                "class Field(Generic[T]):\n"
                "    def clean(self):\n"
                "        return self.parse()\n"
                "\n"
                "    def parse(self):\n"
                "        return None\n"
                "\n\n"
                "class QuantityField(Field[int]):\n"
                "    def parse(self):\n"
                "        return 1\n"
            )
        },
        dead_code=False,
    )
    extends = {(e.source_id, e.target_id) for e in g.iter_edges() if e.type == "EXTENDS"}
    assert ("shop/forms.py:QuantityField:Class", "shop/forms.py:Field:Class") in extends
    assert "shop/forms.py:QuantityField.parse:Method" in _edges(g, "shop/forms.py:Field.clean:Method")
