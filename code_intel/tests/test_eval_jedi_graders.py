"""The Jedi graders: override dispatch is its own verdict, AGREE is class-exact, impact walks upstream sets."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("jedi")

from eval.jedi_calls import Oracle
from eval.jedi_recall import _innermost, _source_definition, _source_scopes, _upstream

SHOP = (
    "class Widget:\n"            # 1
    "    def render(self):\n"    # 2
    "        return 1\n"         # 3
    "\n"                         # 4
    "    def show(self):\n"      # 5
    "        return self.render()\n"  # 6
    "\n\n"                       # 7-8
    "class FancyWidget(Widget):\n"   # 9
    "    def render(self):\n"    # 10
    "        return 2\n"         # 11
)


def test_dispatch_verdict_and_class_exact_agree(tmp_path: Path) -> None:
    (tmp_path / "widget.py").write_text(SHOP)
    oracle = Oracle(tmp_path)
    base_span, sub_span = (2, 3), (10, 11)
    # the base edge: Jedi agrees
    assert oracle.judge("widget.py", 6, "Widget.render", "Method", "widget.py", callee_span=base_span)[0] == "AGREE"
    # the override, same file and name but another class: not AGREE ...
    assert oracle.judge("widget.py", 6, "FancyWidget.render", "Method", "widget.py", callee_span=sub_span)[0] == "DISAGREE"
    # ... unless the grader is told it overrides the method Jedi found
    verdict, where = oracle.judge("widget.py", 6, "FancyWidget.render", "Method", "widget.py", callee_span=sub_span,
                                  is_override=lambda rel, line, name: (rel, line) == ("widget.py", 2))
    assert verdict == "DISPATCH" and where.startswith("widget.py:2")


def test_upstream_is_transitive_to_the_depth_and_skips_the_target() -> None:
    up = {"t": {"a", "t"}, "a": {"b"}, "b": {"c"}, "c": {"t"}}
    assert _upstream(up, "t", 1) == {"a"}
    assert _upstream(up, "t", 3) == {"a", "b", "c"}


def test_source_scopes_name_nested_defs_and_bucket_them_from_the_source(tmp_path: Path) -> None:
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "flow.py").write_text(
        "def register(app):\n"          # 1
        "    def tool(order):\n"        # 2
        "        return order\n"        # 3
        "    return tool\n"             # 4
        "\n\n"                          # 5-6
        "try:\n"                        # 7
        "    from fast import total\n"  # 8
        "except ImportError:\n"         # 9
        "    def total(order):\n"       # 10
        "        return order\n"        # 11
        "\n\n"                          # 12-13
        "class Cart:\n"                 # 14
        "    def add(self):\n"          # 15
        "        def check():\n"        # 16
        "            return 1\n"        # 17
        "        return check()\n"      # 18
    )
    where: dict[str, str] = {}
    scopes = _source_scopes(tmp_path, "shop/flow.py", where)
    assert _innermost(scopes, "shop/flow.py", 3) == "shop/flow.py:register.tool:Function"
    assert _innermost(scopes, "shop/flow.py", 17) == "shop/flow.py:Cart.add.check:Function"
    assert _innermost(scopes, "shop/flow.py", 18) == "shop/flow.py:Cart.add:Method"
    # a callee the graph may lack is still named from the source (an honest miss, never a dropped site)
    assert _source_definition(scopes, 2, "tool") == "shop/flow.py:register.tool:Function"
    assert _source_definition(scopes, 10, "total") == "shop/flow.py:total:Function"
    assert _source_definition(scopes, 2, "missing") is None
    assert where == {
        "shop/flow.py:register.tool:Function": "in a def",
        "shop/flow.py:Cart.add.check:Function": "in a def",
        "shop/flow.py:total:Function": "under if/try",
    }
