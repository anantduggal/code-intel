"""Inside an ``isinstance(x, C)`` guard, a method call on ``x`` is a call on ``C``.

The guard narrows the receiver in the branch it protects, as a type checker does: an ``if``/``elif`` body, the true
side of ``a if isinstance(x, C) else b``, the right side of ``isinstance(x, C) and ...``, and the statements after an
``assert isinstance(x, C)`` in its block. The receiver may be a name or an attribute (``self.title``). Of a tuple of
classes each is possible. A branch that rebinds the receiver (or the name an attribute receiver starts from), and code outside the
guarded branch are not narrowed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.tests.graph_fixture import build_python_graph, called_by
from pipeline import call_tracer
from pipeline._call_tracing import bindings, callee_syntax, scope_syntax

SHOP = {
    "shop/__init__.py": "",
    "shop/text.py": ("class Text:\n    def copy(self):\n        return self\n\n\nclass Label:\n    def copy(self):\n        return self\n"),
}
COPY = "shop/text.py:Text.copy:Method"


def _callees(tmp_path: Path, body: str) -> set[str]:
    app = f"from shop.text import Label, Text\n\n\ndef show(value, other):\n{body}"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    return {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:show:Function"}


@pytest.mark.parametrize(
    "body",
    [
        "    if isinstance(value, Text):\n        return value.copy()\n",
        "    if isinstance(value, str):\n        return value\n    elif isinstance(value, Text):\n        return value.copy()\n",
        "    return value.copy() if isinstance(value, Text) else value\n",
        "    return isinstance(value, Text) and value.copy()\n",
        "    if isinstance(value, Text):\n        for _ in range(2):\n            value.copy()\n",
        "    assert isinstance(value, Text)\n    return value.copy()\n",
        "    if other:\n        assert isinstance(value.title, Text)\n        return value.title.copy()\n",
    ],
)
def test_a_method_call_inside_an_isinstance_guard_resolves_to_the_class(tmp_path: Path, body: str) -> None:
    assert COPY in _callees(tmp_path, body)


def test_an_attribute_receiver_is_narrowed_too(tmp_path: Path) -> None:
    app = (
        "from shop.text import Text\n\n\nclass Panel:\n    def __init__(self, title):\n        self.title = title\n\n"
        "    def render(self):\n        if isinstance(self.title, Text):\n            return self.title.copy()\n"
    )
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    calls = {e.target_id for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.source_id == "app.py:Panel.render:Method"}
    assert COPY in calls


@pytest.mark.parametrize(
    "body",
    [
        "    if isinstance(value, Text):\n        pass\n    return value.copy()\n",  # after the guarded branch
        "    if isinstance(value, Text):\n        pass\n    else:\n        return value.copy()\n",  # the else branch
        "    if isinstance(value, Text):\n        value = other\n        return value.copy()\n",  # rebound in the branch
        "    if isinstance(other, Text):\n        return value.copy()\n",  # another name is guarded
        "    return value.copy() if not isinstance(value, Text) else value\n",  # a negated guard
        "    value.copy()\n    assert isinstance(value, Text)\n",  # before the assert
        "    if other:\n        assert isinstance(value, Text)\n    return value.copy()\n",  # the assert's block ended
        "    assert isinstance(value, Text)\n    value = other\n    return value.copy()\n",  # rebound after it
        "    assert isinstance(value.title, Text)\n    value = other\n    return value.title.copy()\n",  # head rebound
    ],
)
def test_outside_the_guarded_branch_nothing_is_narrowed(tmp_path: Path, body: str) -> None:
    assert COPY not in _callees(tmp_path, body)


def test_each_of_several_tested_classes_is_possible(tmp_path: Path) -> None:
    app = "from shop.text import Label, Text\n\n\ndef show(value):\n    if isinstance(value, (Text, Label)):\n        return value.copy()\n"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    assert called_by(graph, "app.py:show:Function") == {COPY: [MAY_RUN], "shop/text.py:Label.copy:Method": [MAY_RUN]}


@pytest.mark.parametrize(
    "guard",
    [
        "assert isinstance(value, (Text, Label))\n    if isinstance(value, Text):\n        return None",
        "if not isinstance(value, (Text, Label)):\n        return None\n    if isinstance(value, Text):\n        return None",
    ],
    ids=["an assert", "an early return"],
)
def test_what_a_later_guard_rules_out_counts_beside_an_earlier_one(tmp_path: Path, guard: str) -> None:
    app = f"from shop.text import Label, Text\n\n\ndef show(value):\n    {guard}\n    return value.copy()\n"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    assert called_by(graph, "app.py:show:Function") == {"shop/text.py:Label.copy:Method": [0.8]}


def test_no_reaching_walk_for_an_unguarded_receiver(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    walked, real = [], call_tracer.reaching
    monkeypatch.setattr(bindings, "reaching", lambda *asked, **options: walked.append(asked) or real(*asked, **options))
    monkeypatch.setattr(callee_syntax, "reaching", lambda *asked, **options: walked.append(asked) or real(*asked, **options))
    monkeypatch.setattr(scope_syntax, "reaching", lambda *asked, **options: walked.append(asked) or real(*asked, **options))
    _callees(tmp_path, "    value.copy()\n" * 20)
    assert walked == []
