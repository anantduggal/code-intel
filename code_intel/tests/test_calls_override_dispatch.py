"""A call to a base method also reaches its in-repo overrides when the receiver's type is declared, not exact:
``self.m()`` / ``cls.m()`` (any subclass of the enclosing class) and annotated receivers. Constructor-typed
receivers are exact (no dispatch); dunders never dispatch."""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import alive_reason, build_python_graph, dead_status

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


PANELS = (
    "class Panel:\n"
    "    def show(self):\n"
    "        return self._draw()\n"
    "\n"
    "    def _draw(self):\n"
    "        return 0\n"
    "\n\n"
    "class FramedPanel(Panel):\n"
    "    def _draw(self):\n"
    "        return 1\n"
    "\n\n"
    "class TitledPanel(FramedPanel):\n"
    "    pass\n"
    "\n\n"
    "class LegacyPanel(Panel):\n"
    "    def _draw(self):\n"
    "        return 2\n"
)
FRAMED_DRAW = "shop/panels.py:FramedPanel._draw:Method"
LEGACY_DRAW = "shop/panels.py:LegacyPanel._draw:Method"


def _panels_built_from(tmp_path: Path, main: str):
    return build_python_graph(tmp_path, {"shop/panels.py": PANELS, "shop/main.py": f"from shop.panels import *\n\n{main}\n"})


def test_a_private_override_of_a_built_subclass_lives_through_dispatch(tmp_path: Path) -> None:
    # Only ``self._draw()`` in Panel.show reaches FramedPanel._draw. A private method is not kept alive by its class
    # being reached; without dispatch only the unresolved-name fallback ("name '_draw' is read") would keep it.
    g = _panels_built_from(tmp_path, "FramedPanel().show()")
    assert alive_reason(g, FRAMED_DRAW) == "has live callers"


def test_an_override_lives_when_only_a_subclass_inheriting_it_is_built(tmp_path: Path) -> None:
    g = _panels_built_from(tmp_path, "TitledPanel().show()")
    assert alive_reason(g, FRAMED_DRAW) == "has live callers"


def test_an_override_in_a_never_built_subclass_is_dead_though_dispatch_reaches_it(tmp_path: Path) -> None:
    g = _panels_built_from(tmp_path, "FramedPanel().show()")
    assert ("shop/panels.py:Panel.show:Method", LEGACY_DRAW) in {(e.source_id, e.target_id) for e in g.iter_edges()}
    assert dead_status(g, "shop/panels.py:LegacyPanel:Class") == "dead"
    assert dead_status(g, LEGACY_DRAW) == "dead"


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
