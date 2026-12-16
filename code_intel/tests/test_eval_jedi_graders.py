"""The Jedi graders: override dispatch is its own verdict, AGREE is class-exact, impact walks upstream sets."""

from __future__ import annotations

from pathlib import Path

import pytest

pytest.importorskip("jedi")

from eval.jedi_calls import Oracle  # noqa: E402
from eval.jedi_recall import _upstream  # noqa: E402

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
