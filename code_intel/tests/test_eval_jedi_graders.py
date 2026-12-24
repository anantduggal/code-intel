"""The Jedi graders: override dispatch is its own verdict, AGREE is class-exact, impact walks upstream sets."""

from __future__ import annotations

import io
import json
from collections import Counter
from pathlib import Path

import pytest

pytest.importorskip("jedi")

from eval.jedi_calls import Oracle, _grade_rows
from eval.jedi_recall import _innermost, _source_definition, _source_scopes, _upstream

pytestmark = pytest.mark.measuring

SHOP = (
    "class Widget:\n"  # 1
    "    def render(self):\n"  # 2
    "        return 1\n"  # 3
    "\n"  # 4
    "    def show(self):\n"  # 5
    "        return self.render()\n"  # 6
    "\n\n"  # 7-8
    "class FancyWidget(Widget):\n"  # 9
    "    def render(self):\n"  # 10
    "        return 2\n"  # 11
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
    verdict, where = oracle.judge(
        "widget.py",
        6,
        "FancyWidget.render",
        "Method",
        "widget.py",
        callee_span=sub_span,
        is_override=lambda rel, line, name: (rel, line) == ("widget.py", 2),
    )
    assert verdict == "DISPATCH" and where.startswith("widget.py:2")


GAUGE = (
    "from shop import make as _\n"  # 1
    "\n\n"  # 2-3
    "class Gauge:\n"  # 4
    "    @property\n"  # 5
    "    def level(self):\n"  # 6
    "        return 1\n"  # 7
    "\n"  # 8
    "    @level.setter\n"  # 9
    "    def level(self, value):\n"  # 10
    "        pass\n"  # 11
    "\n"  # 12
    "    def raised(self, level):\n"  # 13
    "        self.level = 2\n"  # 14
    "        return level == self.level\n"  # 15
    "\n"  # 16
    "    def other(self):\n"  # 17
    "        return _()\n"  # 18
)


def test_jedi_is_asked_at_the_place_of_the_call_not_at_the_first_word_like_it(tmp_path: Path) -> None:
    (tmp_path / "gauge.py").write_text(GAUGE)
    (tmp_path / "shop.py").write_text("def make():\n    return 1\n")
    oracle = Oracle(tmp_path)
    # the parameter ``level`` stands first in line 15, and another name than ``make`` is called in line 18
    read = oracle.judge("gauge.py", 15, "Gauge.level", "Method", "gauge.py", callee_span=(5, 7), column=29, property_of=(4, 18))
    assert read[0] == "AGREE"  # also after ``self.level = 2``, which runs the setter and holds no value of its own
    assert oracle.judge("gauge.py", 18, "make", "Function", "shop.py", callee_span=(1, 2), column=15)[0] == "AGREE"
    (tmp_path / "read.py").write_text(GAUGE.replace("self.level = 2", "pass"))  # never set: Jedi names the setter, the later of the two
    read = oracle.judge("read.py", 15, "Gauge.level", "Method", "read.py", callee_span=(5, 7), column=29, property_of=(4, 18))
    assert read == ("AGREE", "read.py:10:level")
    # the parameter of that name in the class is no property
    apart = oracle.judge("gauge.py", 15, "Gauge.level", "Method", "gauge.py", callee_span=(5, 7), column=17, property_of=(4, 18))
    assert apart[0] == "DISAGREE"


def test_an_object_runs_the_call_that_its_class_inherits(tmp_path: Path) -> None:
    (tmp_path / "bell.py").write_text(
        "class Bell:\n    def __call__(self):\n        return 1\n\n\nclass Gong(Bell):\n    pass\n\n\ndef ring():\n    gong = Gong()\n    return gong()\n"
    )
    oracle = Oracle(tmp_path)
    call = ("bell.py", 12, "Bell.__call__", "Method", "bell.py")
    assert oracle.judge(*call, callee_span=(2, 3), column=11, runs_its_call=lambda rel, line: (rel, line) == ("bell.py", 6))[0] == "AGREE"
    assert oracle.judge(*call, callee_span=(2, 3), column=11, runs_its_call=lambda rel, line: False)[0] == "DISAGREE"


def test_a_link_without_a_written_call_is_not_graded(tmp_path: Path) -> None:
    out, tally = io.StringIO(), Counter()
    rows = [
        ("a.py:test_x:Function", "a.py", "a.py:x:Function", "Function", "a.py", json.dumps({"resolution_tier": tier}))
        for tier in ("fixture", "constructor_init")
    ]
    _grade_rows(rows, out, tally, None, {}, lambda _: None, lambda _: None)
    assert not tally and not out.getvalue()


def test_upstream_is_transitive_to_the_depth_and_skips_the_target() -> None:
    up = {"t": {"a", "t"}, "a": {"b"}, "b": {"c"}, "c": {"t"}}
    assert _upstream(up, "t", 1) == {"a"}
    assert _upstream(up, "t", 3) == {"a", "b", "c"}


def test_source_scopes_name_nested_defs_and_bucket_them_from_the_source(tmp_path: Path) -> None:
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "flow.py").write_text(
        "def register(app):\n"  # 1
        "    def tool(order):\n"  # 2
        "        return order\n"  # 3
        "    return tool\n"  # 4
        "\n\n"  # 5-6
        "try:\n"  # 7
        "    from fast import total\n"  # 8
        "except ImportError:\n"  # 9
        "    def total(order):\n"  # 10
        "        return order\n"  # 11
        "\n\n"  # 12-13
        "class Cart:\n"  # 14
        "    def add(self):\n"  # 15
        "        def check():\n"  # 16
        "            return 1\n"  # 17
        "        return check()\n"  # 18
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
