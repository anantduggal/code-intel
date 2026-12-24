"""``import shop.views`` and then ``shop.views.View``: the class is found in every place that can name one, as it is after ``from
shop.views import View``."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.graph_fixture import build_python_graph

SHOP = {
    "shop/__init__.py": "from . import tools\n",
    "shop/tools.py": "class Tool:\n    def go(self): ...\n",
    "shop/lonely.py": "class Lonely:\n    def go(self): ...\n",
    "shop/views.py": (
        "class View:\n    def go(self): ...\n\n    @classmethod\n    def make(cls): return cls()\n\n    def same(self): return self\n\n    class Row:\n        def go(self): ...\n\n\n"
        "def run() -> View: ...\n\n\ndef made(): return View()\n\n\nMAIN = View()\n"
    ),
    "shop/deep/__init__.py": "class Shallow:\n    def go(self): ...\n",
    "shop/deep/more.py": "class Deep:\n    def go(self): ...\n",
}
HEAD = "import shop.views\nimport shop.deep.more\n\n\n"
USES = {
    "a parameter": ("def use(v: shop.views.View): v.go()", {"View.go"}),
    "a parameter that can be missing": ("def use(v: 'shop.views.View | None'): v.go()", {"View.go"}),
    "a result": ("def give() -> shop.views.View: ...\n\n\ndef use(): give().go()", {"give", "View.go"}),
    "isinstance": ("def use(v):\n    if isinstance(v, shop.views.View): v.go()", {"View.go"}),
    "made and used": ("def use(): shop.views.View().go()", {"View", "View.go"}),
    "made with a name": ("def use():\n    v = shop.views.View()\n    v.go()", {"View", "View.go"}),
    "a class method": ("def use(): shop.views.View.make().go()", {"View.make", "View.go"}),
    "what a function gives": ("def use(): shop.views.run().go()", {"run", "View.go"}),
    "a value of the module": ("def use(): shop.views.MAIN.go()", {"View.go"}),
    "a nested class": ("def use(r: shop.views.View.Row): r.go()", {"View.Row.go"}),
    "three deep": ("def use(d: shop.deep.more.Deep): d.go()", {"Deep.go"}),
    "a module that the package imports": ("def use(t: shop.tools.Tool): t.go()", {"Tool.go"}),
    "a module that nobody imports": ("def use(v: shop.lonely.Lonely): v.go()", set()),
    "a variable of the module's name": ("def use(shop): shop.views.View().go()", set()),
}


@pytest.mark.parametrize(("use", "called"), USES.values(), ids=USES)
def test_a_class_by_its_dotted_name(tmp_path: Path, use: str, called: set[str]) -> None:
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": f"{HEAD}{use}\n"}, dead_code=False)
    assert {e.target_id.split(":")[1] for e in graph.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")} == called


@pytest.mark.parametrize(
    ("value", "below"),
    [
        ("View()", False),
        ("View().same()", False),
        ("View.make()", False),
        ("made()", False),
        ("run()", True),
        ("MAIN", False),
        ("View.make().same()", False),
    ],
)
def test_what_is_made_through_a_dotted_name_is_just_that_class(tmp_path: Path, value: str, below: bool) -> None:
    app = f"{HEAD}class Own(shop.views.View):\n    def go(self): ...\n\n\ndef use(): shop.views.{value}.go()\n"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    calls = {e.target_id.split(":")[1] for e in graph.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")}
    assert {name for name in calls if name.endswith(".go")} == {"View.go", *(["Own.go"] if below else [])}


@pytest.mark.parametrize(
    "use", ["def use(views): views.View().go()", "def use(View): View().go()", "def use(views):\n    v = views.View()\n    v.go()"]
)
def test_a_parameter_of_an_imported_name_is_not_the_import(tmp_path: Path, use: str) -> None:
    app = f"from shop import views\nfrom shop.views import View\n\n\n{use}\n"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    assert graph.get_edges(EdgeType.CALLS, source_id="app.py:use:Function") == []


DEFAULTS = {
    "the module that the file imports": ("views=views", "views.View().go()", {"View.go": 0.6}),
    "another module": ("views=more", "views.Deep().go()", {"Deep.go": 0.6}),
    "another, asked for a class of the file's": ("views=more", "views.View().go()", {}),
    "a dotted name": ("views=shop.views", "views.View().go()", {"View.go": 0.6}),
    "a value of a module": ("main=views.MAIN", "main.go()", {"View.go": 0.6}),
    "two steps on": ("views=views", "views.View.make().same().go()", {"View.go": 0.6}),
    "in a function inside": ("views=views", "return lambda: views.View().go()", {"View.go": 0.6}),
    "nothing": ("views=None", "views.View().go()", {}),
    "set to something else": ("views=views", "views = other()\n    views.View().go()", {}),
    "with a type": ("views: Other = views", "views.View().go()", {}),
}


@pytest.mark.parametrize(("parameter", "body", "called"), DEFAULTS.values(), ids=DEFAULTS)
def test_a_parameter_may_be_what_its_default_names(tmp_path: Path, parameter: str, body: str, called: dict[str, float]) -> None:
    """A caller can hand in another, so the link is possible."""
    app = f"import shop.views\nfrom shop import views\nfrom shop.deep import more\n\n\ndef use({parameter}):\n    {body}\n"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    calls = graph.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")
    assert {name: e.confidence for e in calls if (name := e.target_id.split(":")[1]).endswith(".go")} == called


@pytest.mark.parametrize(
    ("bound", "linked"),
    [
        ("try:\n        from shop import views\n    except ImportError:\n        views = None\n    views.View()", True),
        ("try:\n        from shop.views import View\n    except ImportError:\n        View = None\n    View()", True),
        ("views = other()\n    views.View()", False),
    ],
    ids=["a module, if it is there", "a class, if it is there", "set to something else"],
)
def test_a_name_that_the_function_itself_binds(tmp_path: Path, bound: str, linked: bool) -> None:
    """An import that can fail binds the name twice, and only the import says what it is."""
    app = f"from shop import views\n\n\ndef use():\n    {bound}.go()\n"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    calls = {e.target_id.split(":")[1] for e in graph.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")}
    assert ("View.go" in calls) is linked


@pytest.mark.parametrize("base", ["shop.views.View", "shop.views.View, Generic[T]", "shop.views.View[int]"])
def test_a_base_class_by_its_dotted_name(tmp_path: Path, base: str) -> None:
    """Without the link nobody knows of the subclass: not who asks what extends ``View``, and no call reaches its ``go``."""
    app = f"from typing import Generic, TypeVar\n\n{HEAD}T = TypeVar('T')\n\n\nclass Own({base}):\n    def go(self): ...\n\n\ndef use(v: shop.views.View): v.go()\n"
    graph = build_python_graph(tmp_path, {**SHOP, "app.py": app}, dead_code=False)
    assert "shop/views.py:View:Class" in {e.target_id for e in graph.get_edges(EdgeType.EXTENDS, source_id="app.py:Own:Class")}
    calls = graph.get_edges(EdgeType.CALLS, source_id="app.py:use:Function")
    assert {e.target_id: e.confidence for e in calls} == {"shop/views.py:View.go:Method": 0.8, "app.py:Own.go:Method": 0.6}
