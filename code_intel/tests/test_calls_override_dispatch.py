"""Calls on declared receivers may reach overrides in the receiver's subclasses."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.graph import each_call, is_derived, one_for_each_pair, places_of
from code_intel.graph_diff import load_graph
from code_intel.models import Edge
from code_intel.tests.differential import Repo, build, run_replay
from code_intel.tests.graph_fixture import alive_reason, build_python_graph, dead_status
from pipeline import call_tracer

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


@pytest.mark.parametrize(
    ("hook", "use", "asynchronous", "parameters", "arguments"),
    [
        ("__enter__", "with value: pass", False, "self", ""),
        ("__exit__", "with value: pass", False, "self, *exc", "None, None, None"),
        ("__aenter__", "async with value: pass", True, "self", ""),
        ("__aexit__", "async with value: pass", True, "self, *exc", "None, None, None"),
    ],
)
@pytest.mark.parametrize("explicit", [False, True], ids=["with", "explicit-hook"])
def test_context_manager_hooks_dispatch_only_on_receivers_that_can_be_subclasses(
    tmp_path: Path,
    hook: str,
    use: str,
    asynchronous: bool,
    parameters: str,
    arguments: str,
    explicit: bool,
) -> None:
    prefix, awaiting = ("async ", "await ") if asynchronous else ("", "")
    if explicit:
        use = f"return {awaiting}value.{hook}({arguments})"
    graph = build_python_graph(
        tmp_path,
        {
            "base.py": (
                f"class Base:\n"
                f"    {prefix}def {hook}({parameters}): return ''\n"
                f"    {prefix}def use(self):\n        {use.replace('value', 'self')}\n"
            ),
            "child.py": (
                f"from base import Base\n\n"
                f"class Child(Base):\n"
                f"    {prefix}def {hook}({parameters}): return {awaiting}super().{hook}({arguments})\n"
                f"class Unrelated:\n"
                f"    {prefix}def {hook}({parameters}): return ''\n"
            ),
            "caller.py": (
                f"from base import Base\n\n"
                f"{prefix}def declared(value: Base):\n    {use}\n"
                f"{prefix}def exact():\n    value = Base()\n    {use}\n"
            ),
        },
        dead_code=False,
    )
    base = f"base.py:Base.{hook}:Method"
    child = f"child.py:Child.{hook}:Method"
    declared = list(graph.get_edges(edge_type=EdgeType.CALLS, source_id="caller.py:declared:Function"))
    self_calls = list(graph.get_edges(edge_type=EdgeType.CALLS, source_id="base.py:Base.use:Method"))

    for edges in (declared, self_calls):
        assert [(edge.confidence, edge.metadata["dispatch_of"]) for edge in edges if edge.target_id == child] == [(0.6, base)]
        assert {(edge.target_id, edge.confidence) for edge in edges} == {(base, 0.8), (child, 0.6)}
    assert set(_edges(graph, "caller.py:exact:Function")) == {"base.py:Base:Class", base}
    assert set(_edges(graph, child)) == {base}


def test_context_manager_reassignment_does_not_dispatch_to_the_annotated_class(tmp_path: Path) -> None:
    graph = build_python_graph(
        tmp_path,
        {
            "managers.py": textwrap.dedent("""\
                class Base:
                    def __enter__(self): return self
                    def __exit__(self, *exc): pass

                class Child(Base):
                    def __enter__(self): return self
                    def __exit__(self, *exc): pass

                class Other:
                    def __enter__(self): return self
                    def __exit__(self, *exc): pass
                """),
            "caller.py": "from managers import Base, Other\n\ndef use(value: Base):\n    value = Other()\n    with value: pass\n",
        },
        dead_code=False,
    )
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id="caller.py:use:Function")
    hooks = {(edge.target_id, edge.confidence) for edge in calls if edge.target_id.endswith(":Method")}
    assert hooks == {("managers.py:Other.__enter__:Method", 0.8), ("managers.py:Other.__exit__:Method", 0.8)}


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


STORES = """from abc import ABC, abstractmethod


class Store(ABC):
    @abstractmethod
    def save(self): ...

    def me(self) -> "Store":
        return self

    @classmethod
    def new(cls):
        return cls()

    def same(self):
        return self

    def again(self):
        return self.same()

    @classmethod
    def disk(cls):
        return Disk()

    @classmethod
    def loaded(cls):
        return load()

    @staticmethod
    def plain():
        return Store()


class Disk(Store):
    def save(self):
        return 1


class Factory:
    def __init__(self):
        self.store = Store()
        self.kept = Store()

    def get(self):
        return Store()

    def fresh(self):
        return Store()

    def use_get(self):
        self.get().save()

    def use_fresh(self):
        self.fresh().save()

    def use_store(self):
        self.store.save()

    def use_kept(self):
        self.kept.save()


class Special(Factory):
    def __init__(self):
        super().__init__()
        self.store = Disk()

    def get(self):
        return Disk()


class Shop:
    store: Store

    def __init__(self, given: Store):
        self.given = given
        self.made = Store()
        self.loaded = load()

    @property
    def other(self) -> Store: ...


def load() -> Store: ...


def made():
    return Store()


def passed_on():
    return load()


STORE: Store = load()
MADE = Store()
"""
DECLARED = {
    "a parameter": "def use(s: Store): s.save()",
    "a result": "def use(): load().save()",
    "a result with a name": "def use():\n    s = load()\n    s.save()",
    "a result handed on": "def use(): passed_on().save()",
    "one of two results": "def use(x):\n    s = load() if x else made()\n    s.save()",
    "a field": "def use(shop: Shop): shop.store.save()",
    "a field set from a parameter": "def use(shop: Shop): shop.given.save()",
    "a field set from a result": "def use(shop: Shop): shop.loaded.save()",
    "a property": "def use(shop: Shop): shop.other.save()",
    "an item": "def use(all: list[Store]): all[0].save()",
    "each of a list": "def use(all: list[Store]):\n    for s in all: s.save()",
    "each in a comprehension": "def use(all: dict[str, Store]): return [s.save() for s in all.values()]",
    "a chain": "def use(s: Store): s.me().save()",
    "what a method gives back of itself": "def use(): load().same().again().save()",
    "of a method that a subclass has its own of": "def use(f: Factory): f.get().save()",
    "of a field that a subclass sets anew": "def use(f: Factory): f.store.save()",
    "of a class method that hands on a declared one": "def use(): Store.loaded().save()",
    "a value of the module": "def use(): STORE.save()",
    "a value checked for its class": "def use(x):\n    if isinstance(x, Store): x.save()",
    "a context": "def use():\n    with load() as s: s.save()",
}
EXACT = {
    "made here": "def use(): Store().save()",
    "made here, with a name": "def use():\n    s = Store()\n    s.save()",
    "made by a function": "def use(): made().save()",
    "made by a class method": "def use(): Store.new().save()",
    "made here, handed on by its own methods": "def use(): Store().same().again().save()",
    "made with a name, handed on": "def use():\n    s = Store.new().same()\n    s.again().save()",
    "of a method that no subclass has": "def use(f: Factory): f.fresh().save()",
    "of a field that no subclass sets": "def use(f: Factory): f.kept.save()",
    "of a static method on a declared one": "def use(): load().plain().save()",
    "of a method of an object made here": "def use(): Factory().get().save()",
    "made in a field": "def use(shop: Shop): shop.made.save()",
    "a value of the module": "def use(): MADE.save()",
}
FORMS = [*((use, {"Store.save", "Disk.save"}) for use in DECLARED.values()), *((use, {"Store.save"}) for use in EXACT.values())]


def test_a_value_of_a_declared_class_may_be_of_one_below_it(tmp_path: Path) -> None:
    """One build, a file for each form."""
    top = "from shop.stores import MADE, STORE, Factory, Shop, Store, load, made, passed_on\n\n\n"
    apps = {f"shop/app{n}.py": f"{top}{use}\n" for n, (use, _) in enumerate(FORMS)}
    graph = build_python_graph(tmp_path, {"shop/stores.py": STORES, **apps}, dead_code=False)
    names = [*(f"declared: {n}" for n in DECLARED), *(f"exact: {n}" for n in EXACT)]
    found = [{t.split(":")[1] for t in _edges(graph, f"{app}:use:Function") if ".save:" in t} for app in apps]
    assert dict(zip(names, found, strict=True)) == {name: called for name, (_, called) in zip(names, FORMS, strict=True)}


def test_a_class_method_gives_what_its_body_returns(tmp_path: Path) -> None:
    app = "from shop.stores import Store\n\n\ndef use(): Store.disk().save()\n"
    graph = build_python_graph(tmp_path, {"shop/stores.py": STORES, "shop/app.py": app}, dead_code=False)
    assert {t.split(":")[1] for t in _edges(graph, "shop/app.py:use:Function") if ".save:" in t} == {"Disk.save"}


@pytest.mark.parametrize(("method", "also"), [("get", True), ("fresh", False), ("store", True), ("kept", False)])
def test_what_an_object_gives_of_itself_can_be_a_subclass_s_own(tmp_path: Path, method: str, also: bool) -> None:
    graph = build_python_graph(tmp_path, {"shop/stores.py": STORES}, dead_code=False)
    saves = {t.split(":")[1] for t in _edges(graph, f"shop/stores.py:Factory.use_{method}:Method") if ".save:" in t}
    assert saves == {"Store.save", *(["Disk.save"] if also else [])}


BASE_FILE = "class Store:\n    def get(self): return 1\n\n    def load(self): return self.fetch()\n"
CALLER_FILES = {f"app/use{n}.py": f"from shop.base import Store\n\n\ndef use{n}(store: Store):\n    return store.get()\n" for n in range(4)}
SUBCLASS_FILE = (
    "from shop.base import Store\n\n\nclass Item: ...\n\n\n"
    "class Redis(Store):\n    item = Item\n\n    def get(self): return 2\n\n    def fetch(self): return 3\n"
)
#: ``load`` makes an ``Item`` through the attribute of a subclass, and by its name, as the only class anywhere that is called so
BASE_WITH_TWO_WAYS = "class Store:\n    def get(self): return 1\n\n    def load(self):\n        Item()\n        return self.item()\n"


def test_an_update_does_not_read_the_callers_of_a_base_class_again_for_an_edit_of_a_subclass(tmp_path: Path, monkeypatch) -> None:
    """Their links to the subclass's methods are derived again for the whole graph anyway."""
    read: list[str] = []
    real = call_tracer._extract_calls_from_file
    monkeypatch.setattr(call_tracer, "_extract_calls_from_file", lambda path, *more: read.append(path) or real(path, *more))
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph" / "graph.db"
    for path, text in {"shop/base.py": BASE_FILE, "shop/redis.py": SUBCLASS_FILE, **CALLER_FILES}.items():
        repo.write(path, text)
    repo.commit("first")
    build(repo.path, db, incremental=False)
    read.clear()
    repo.write("shop/redis.py", SUBCLASS_FILE + "\n\nLIMIT = 3\n")
    build(repo.path, db, incremental=True)
    assert read == ["shop/redis.py"]
    reached = {(e.source_id, e.target_id) for e in load_graph(db.parent).iter_edges() if e.type == "CALLS"}
    assert {(f"app/use{n}.py:use{n}:Function", "shop/redis.py:Redis.get:Method") for n in range(4)} <= reached


@pytest.mark.parametrize("base", [BASE_FILE, BASE_WITH_TWO_WAYS], ids=["a method", "a class in two ways"])
def test_an_update_gives_the_links_to_subclasses_that_a_full_build_does(tmp_path: Path, base: str) -> None:
    def put(path: str, text: str):
        return lambda repo: repo.write(path, text)

    steps = [
        ("one more line", put("shop/redis.py", SUBCLASS_FILE + "\n\nLIMIT = 3\n")),
        ("without its base", put("shop/redis.py", SUBCLASS_FILE.replace("(Store)", ""))),
        ("with it again", put("shop/redis.py", SUBCLASS_FILE)),
        ("without the method", put("shop/redis.py", SUBCLASS_FILE.replace("def fetch", "def fetched"))),
        ("under another name", put("shop/redis.py", SUBCLASS_FILE.replace("Redis", "Cache"))),
        ("one more subclass", put("shop/disk.py", SUBCLASS_FILE.replace("Redis", "Disk"))),
        ("gone", lambda repo: (repo.path / "shop/redis.py").unlink()),
        ("the base without the method", put("shop/base.py", base.replace("def get", "def got"))),
        ("the base as it was", put("shop/base.py", base)),
        ("a base above it", put("shop/base.py", f"class Any:\n    def get(self): return 0\n\n\n{base.replace('Store:', 'Store(Any):')}")),
    ]
    beside = {f"shop/beside{n}.py": f"N = {n}\n" for n in range(9)}
    done = run_replay(tmp_path, steps, initial_files={"shop/base.py": base, "shop/redis.py": SUBCLASS_FILE, **CALLER_FILES, **beside})
    assert all(step.incremental_path_taken for step in done)
    assert [step.name for step in done if step.db_diff] == []


@pytest.mark.parametrize(
    "body",
    [
        "super().invoke()\n            return other.invoke()",
        "other.invoke()\n            return super().invoke()",
        "return super().invoke(), other.invoke()",
        "return other.invoke(), self.invoke(), super().invoke()",
    ],
    ids=["the surer one first", "the surer one last", "on one line", "on two classes"],
)
def test_overrides_stay_where_a_surer_call_leads_to_the_same_method(tmp_path: Path, body: str) -> None:
    """``super().invoke()`` and a call on what may be one of several lead to ``Command.invoke``, and storage keeps one link of the two."""
    commands = f"""
    class Command:
        def invoke(self): return 1


    class Late(Command):
        def invoke(self): return 2


    class Thing:
        def invoke(self): return 3


    class Group(Command):
        def invoke(self, other: Command | Thing = None):
            {body}


    class Below(Group):
        def invoke(self): return 4
    """
    files = {"shop/commands.py": textwrap.dedent(commands).lstrip(), "shop/apart.py": "PAD = 1\n"}
    steps = [("elsewhere", lambda repo: repo.write("shop/apart.py", "PAD = 2\n"))]
    [step] = run_replay(tmp_path, steps, initial_files=files | {f"pad/m{n}.py": "PAD = 1\n" for n in range(9)})
    called = {edge.target_id for edge in step.full.iter_edges() if edge.type == "CALLS" and "Group.invoke" in edge.source_id}
    assert "shop/commands.py:Late.invoke:Method" in called
    assert step.incremental_path_taken and step.db_diff == ""


#: ``load`` makes an ``Item`` itself, and may make one through the attribute of a subclass; by its name alone (0.5), or imported (1.0).
MADE_TWICE = "class Store:\n    def load(self):\n        Item()\n        return self.item()\n"
ITEMS = "class Item: ...\n\n\nclass Other: ...\n"
HOLDS_ONE = "from shop.base import Store\nfrom shop.items import Item, Other\n\n\nclass Redis(Store):\n    item = Item\n"


@pytest.mark.parametrize("base", [MADE_TWICE, f"from shop.items import Item\n\n\n{MADE_TWICE}"], ids=["by its name alone", "imported"])
def test_a_call_and_a_call_through_a_subclass_of_one_class_come_and_go_by_themselves(tmp_path: Path, base: str) -> None:
    files = {"shop/base.py": base, "shop/items.py": ITEMS, "shop/redis.py": HOLDS_ONE} | {f"pad/m{n}.py": "PAD = 1\n" for n in range(9)}
    steps = [
        ("elsewhere", lambda repo: repo.write("pad/m0.py", "PAD = 2\n")),
        ("the subclass holds another class", lambda repo: repo.write("shop/redis.py", HOLDS_ONE.replace("item = Item", "item = Other"))),
        ("and the first again", lambda repo: repo.write("shop/redis.py", HOLDS_ONE)),
        ("the file itself", lambda repo: repo.write("shop/base.py", base.replace("return self", "x = 1; return self"))),
        ("elsewhere once more", lambda repo: repo.write("pad/m0.py", "PAD = 3\n")),
    ]
    done = run_replay(tmp_path, steps, initial_files=files)
    assert all(step.incremental_path_taken for step in done)
    [link] = [e for e in done[-1].full.iter_edges() if e.type == "CALLS" and e.target_id == "shop/items.py:Item:Class"]
    assert len(places_of(link.metadata)) == 2  # else this test has nothing to lose
    assert [step.name for step in done if step.db_diff] == []


def test_an_edit_of_a_python_file_leaves_the_overrides_of_another_language(tmp_path: Path) -> None:
    pytest.importorskip("tree_sitter_cpp")
    store = "class Store {\npublic:\n  virtual int get() { return 1; }\n};\n\nclass Redis : public Store {\npublic:\n  int get() override { return 2; }\n};\n"
    files = {"cpp/store.cpp": f"{store}\nint use(Store* s) {{ return s->get(); }}\n"} | {f"app/m{n}.py": "PAD = 1\n" for n in range(9)}
    steps = [
        ("an edit of Python", lambda repo: repo.write("app/m0.py", "PAD = 2\n")),
        ("an edit of C++", lambda repo: repo.write("cpp/store.cpp", files["cpp/store.cpp"].replace("return 2", "return 3"))),
        ("Python again", lambda repo: repo.write("app/m0.py", "PAD = 3\n")),
    ]
    done = run_replay(tmp_path, steps, initial_files=files)
    for step in done:
        assert any("Redis::get" in edge.target_id and "use" in edge.source_id for edge in step.full.iter_edges())
    assert done[0].incremental_path_taken and [step.name for step in done if step.db_diff] == []


def test_a_stored_link_that_is_joined_once_more_keeps_its_marks() -> None:
    sure = Edge("a", "b", EdgeType.CALLS, 0.8, {"call_at": [1, 0]})
    may = Edge("a", "b", EdgeType.CALLS, 0.6, {"call_at": [2, 0], "dispatch_from": "Base"})
    once, *_ = one_for_each_pair([sure, may], {"a", "b"})
    again, *_ = one_for_each_pair([*once.values(), Edge("a", "b", EdgeType.CALLS, 0.6, {"call_at": [3, 0]})], {"a", "b"})
    [link] = again.values()
    assert [call for call in each_call(link) if "dispatch_from" in call.metadata] == [may]
    assert link.metadata["places"] == [[1, 0], [2, 0, 0.6], [3, 0, 0.6]]


@pytest.mark.parametrize("sure", [0.5, 1.0], ids=["the derived one stays", "the own one stays"])
def test_a_link_of_three_gives_back_what_its_file_says(sure: float) -> None:
    ours = [Edge("a", "b", EdgeType.CALLS, sure, {"call_at": [1, 0]}), Edge("a", "b", EdgeType.CALLS, 0.5, {"call_at": [2, 0]})]
    derived = Edge("a", "b", EdgeType.CALLS, 0.6, {"call_at": [3, 0], "derived": True})
    [alone] = one_for_each_pair(ours, {"a", "b"})[0].values()
    [link] = one_for_each_pair([*ours, derived], {"a", "b"})[0].values()
    assert len(places_of(link.metadata)) == 3 and each_call(link) == [*ours, derived]
    own = [call for call in each_call(link) if not is_derived(call)]
    assert [*one_for_each_pair(own, {"a", "b"})[0].values()] == [alone]
