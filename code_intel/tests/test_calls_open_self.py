"""``self.x(...)`` where neither the class nor a base has a method ``x``: a subclass's method runs (``Storage.save`` calls
``self._save``), or ``x`` is an attribute that holds a class (``storage_class = FileStorage``)."""

from __future__ import annotations

import random
from collections.abc import Callable
from pathlib import Path

import pytest

from code_intel.constants import USED_ON_VALUE
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph, dead_status

STORAGE = "class Storage:\n    def save(self, name):\n        return self._write(name)\n"
DISK = "from shop.storage import Storage\n\n\nclass Disk(Storage):\n    def _write(self, name):\n        return 1\n"
MEMORY = "from shop.disk import Disk\n\n\nclass Cached(Disk):\n    def _write(self, name):\n        return 2\n"
BOXES = "class Box:\n    def __init__(self, size=0):\n        self.size = size\n\n\nclass Crate(Box):\n    pass\n\n\ndef make_box():\n    return Box()\n"
MAKER = "from shop.boxes import Box, Crate, make_box\n\n\nclass Maker:\n    box_class = Box\n\n    def make(self):\n        return self.box_class(3)\n"


def _calls(graph: KnowledgeGraph, caller: str) -> dict[str, tuple[str, float, int]]:
    """What ``caller`` (``storage.py:Storage.save:Method``) calls: target -> tier, confidence, line."""
    short = lambda i: i.removeprefix("shop/")  # noqa: E731
    return {
        short(e.target_id): (e.metadata["resolution_tier"], e.confidence, e.metadata.get("call_line", 0))
        for e in graph.iter_edges()
        if e.type == "CALLS" and short(e.source_id) == caller
    }


def _build(tmp_path: Path, files: dict[str, str]) -> KnowledgeGraph:
    return build_python_graph(tmp_path, {"shop/__init__.py": "", **{f"shop/{k}.py": v for k, v in files.items()}}, dead_code=False)


def test_a_method_only_subclasses_define_is_called_in_each_of_them(tmp_path):
    """Direct and indirect subclasses, each in another file, that the caller's file does not import."""
    graph = _build(tmp_path, {"storage": STORAGE, "disk": DISK, "cached": MEMORY})
    assert _calls(graph, "storage.py:Storage.save:Method") == {
        "disk.py:Disk._write:Method": ("override_dispatch", 0.6, 3),
        "cached.py:Cached._write:Method": ("override_dispatch", 0.6, 3),
    }


def test_a_name_that_unittest_has_too_is_a_name_like_any_other(tmp_path):
    graph = _build(tmp_path, {"storage": STORAGE.replace("_write", "assertEqual"), "disk": DISK.replace("_write", "assertEqual")})
    assert set(_calls(graph, "storage.py:Storage.save:Method")) == {"disk.py:Disk.assertEqual:Method"}


def test_every_one_of_many_subclasses_is_reached(tmp_path):
    many = "".join(f"\n\nclass Disk{i}(Storage):\n    def _write(self, name):\n        return {i}\n" for i in range(60))
    graph = _build(tmp_path, {"storage": STORAGE + many})
    assert len(_calls(graph, "storage.py:Storage.save:Method")) == 60


def test_a_method_a_base_defines_is_resolved_as_before(tmp_path):
    base = "class Root:\n    def _write(self, name):\n        return 0\n\n\n" + STORAGE.replace("class Storage:", "class Storage(Root):")
    calls = _calls(_build(tmp_path, {"storage": base, "disk": DISK}), "storage.py:Storage.save:Method")
    assert calls["storage.py:Root._write:Method"][0] == "receiver_method"
    assert set(calls) == {"storage.py:Root._write:Method", "disk.py:Disk._write:Method"}


@pytest.mark.parametrize(
    "call",
    ["self.__write(name)", "self._write", "other._write(name)"],
    ids=["a private name", "a name not called", "another object's"],
)
def test_what_is_no_open_call(tmp_path, call):
    name = call.partition(".")[2].partition("(")[0]
    files = {"storage": STORAGE.replace("self._write(name)", call).replace("(self, name)", "(self, name, other=None)"),
             "disk": DISK.replace("_write", name)}  # fmt: skip
    found = _calls(_build(tmp_path, files), "storage.py:Storage.save:Method")
    assert {target: how for target, how in found.items() if how[0] != USED_ON_VALUE} == {}  # ``other`` may be anything that has it


#: ``go`` as Parent has it, and the call that starts it. Child and Decoy each define ``run``.
OWN_OBJECT = {
    "a second parameter called cls": ("def go(self, cls: Decoy):\n        return cls.run()", "Child().go(Decoy())"),
    "a second parameter called self": ("def go(this, self):\n        return self.run()", "Child().go(Decoy())"),
    "a receiver called this": ("def go(this):\n        return this.run()", "Child().go()"),
    "a class method's klass": ("@classmethod\n    def go(klass):\n        return klass.run(klass)", "Child.go()"),
    "a class method's self": ("@classmethod\n    def go(self):\n        return self.run(self)", "Child.go()"),
    "a dunder method": ("def go(self):\n        return self.__call__()", "Child().go()"),
    "self bound again": ("def go(self):\n        self = Decoy()\n        return self.run()", "Child().go()"),
    "self bound by a loop": ("def go(self):\n        for self in [Decoy()]:\n            return self.run()", "Child().go()"),
    "a comprehension's self": ("def go(self):\n        return [self.run() for self in [Decoy()]][0]", "Child().go()"),
    "a lambda's self": ("def go(self):\n        return (lambda self: self.run())(Decoy())", "Child().go()"),
    "a lambda that reads it": ("def go(self):\n        return (lambda: self.run())()", "Child().go()"),
    "a closure": ("def go(self):\n        def inner():\n            return self.run()\n        return inner()", "Child().go()"),
    "a nested function's self": ("def go(self):\n        def inner(self):\n            return self.run()\n        return inner(Decoy())", "Child().go()"),
    "a static method": ("@staticmethod\n    def go(self):\n        return self.run()", "Child.go(Decoy())"),
    "a staticmethod of the project's own": ("@kept\n    def go(self):\n        return self.run()", "Child().go()"),
    "a default value": ("def go(self=Decoy()):\n        return self.run()", "Child().go()"),
    "all arguments in one": ("def go(*self):\n        return self[0].run()", "Child().go()"),
    "a decorator that hands out another object": ("@on_decoy\n    def go(self):\n        return self.run()", "Child().go()"),
    "staticmethod by an import": ("@standalone\n    def go(item):\n        return item.run()", "Child.go(Decoy())"),
    "staticmethod of builtins": ("@builtins.staticmethod\n    def go(item):\n        return item.run()", "Child.go(Decoy())"),
    "classmethod by an import": ("@of_class\n    def go(klass):\n        return klass.run(klass)", "Child.go()"),
    "bound again by a match": ("def go(obj):\n        match Decoy():\n            case Decoy() as obj:\n                return obj.run()", "Child().go()"),
    "bound again by a walrus": ("def go(obj):\n        return [(obj := Decoy()) for _ in 'a'] and obj.run()", "Child().go()"),
    "bound again from inside": ("def go(obj):\n        def inner():\n            nonlocal obj\n            obj = Decoy()\n        inner()\n        return obj.run()", "Child().go()"),
    "bound again by its class": ("def go(item):\n        return item.run()\n\n    go = staticmethod(go)", "Child.go(Decoy())"),
    "held by another name of the class": ("def pay(item):\n        return item.run()\n\n    go = staticmethod(pay)", "Child.go(Decoy())"),
    "bound again by a tuple in with": (
        "def go(self):\n        with contextlib.nullcontext((1, Decoy())) as (_, self):\n            return self.run()", "Child().go()"),
    "a lambda's own": ("def go(self):\n        def inner(k=lambda self: self.run()):\n            return k(Decoy())\n        return inner()", "Child().go()"),
    "bound again by except": ("def go(self):\n        try:\n            raise Decoy.Error\n        except Decoy.Error as self:\n            return self.run()", "Child().go()"),
    "a second name": ("def pay(this):\n        return this.run()\n\n    go = pay", "Child().go()"),
    "a property with a setter": (
        "@property\n    def go(this):\n        return this.run()\n\n    @go.setter\n    def go(this, value):\n        this.value = value", "Child().go"),
}  # fmt: skip
UNPROVEN = {"a staticmethod of the project's own", "all arguments in one", "classmethod by an import"}


@pytest.mark.parametrize(("go", "start"), OWN_OBJECT.values(), ids=OWN_OBJECT)
def test_a_methods_own_object_is_its_first_parameter_whatever_its_name(tmp_path, request, go, start):
    source = (
        "import builtins\nimport contextlib\nfrom builtins import staticmethod as standalone\n\n\n"
        "def on_decoy(f):\n    return lambda self: f(Decoy())\n\n\ndef kept(f):\n    return f\n\n\nclass Decoy:\n    def run(self):\n        return 'Decoy.run'\n\n    class Error(Exception):\n        def run(self):\n            return 'Decoy.Error.run'\n\n\n"
        f"class Parent:\n    {go}\n\n\n"
        "class Child(Parent):\n    def run(self):\n        return 'Child.run'\n\n    def __call__(self):\n        return 'Child.__call__'\n"
    )
    source = source.replace("@kept", "@staticmethod").replace("def kept", "def staticmethod") if "@kept" in go else source
    source = (
        source.replace("import builtins\n", "import builtins\nfrom builtins import classmethod as of_class\n")
        if "@of_class" in go
        else source
    )
    namespace: dict = {}
    exec(source, namespace)
    runs = eval(start, namespace)
    graph = _build(tmp_path, {"own": source})
    found = {
        t.split(":")[1]
        for caller in ("Parent.go:Method", "Parent.pay:Method", "Parent.go.inner:Function")
        for t in _calls(graph, f"own.py:{caller}")
    }
    assert {t for t in found if t.endswith((".run", ".__call__"))} <= {runs}
    if runs.startswith("Child") and request.node.callspec.id not in UNPROVEN:
        assert runs in found


@pytest.mark.parametrize(
    "binding",
    [
        "from marks import *",
        "from builtins import classmethod\nfrom marks import *",
        "match staticmethod:\n    case classmethod:\n        pass",
        "for classmethod in [staticmethod]:\n    pass",
        "def rename():\n    global classmethod\n    classmethod = staticmethod\n\n\nrename()",
    ],
)
def test_a_decorator_that_the_file_may_have_bound_again_proves_nothing(tmp_path, binding):
    own = f"{binding}\n\n\nclass Parent:\n    @classmethod\n    def go(item):\n        return item.run()\n\n\nclass Child(Parent):\n    def run(self):\n        return 1\n"
    graph = _build(tmp_path, {"own": own, "marks": "classmethod = staticmethod\n"})
    assert not _calls(graph, "own.py:Parent.go:Method")


def test_a_receiver_of_any_name_may_run_the_class_s_own_method_too(tmp_path):
    own = "class Parent:\n    def go(this):\n        return this.run()\n\n    def run(this):\n        return 1\n\n\nclass Child(Parent):\n    def run(this):\n        return 2\n"
    found = _calls(_build(tmp_path, {"own": own}), "own.py:Parent.go:Method")
    assert {(t.split(":")[1], confidence) for t, (_, confidence, _) in found.items()} == {("Parent.run", 0.6), ("Child.run", 0.6)}


@pytest.mark.parametrize(
    ("classes", "runs"),
    [
        ("class Parent(Base):\n    make = Box\n", "Box:Class"),
        ("class Parent(Base):\n    make = None\n", None),
        ("class Middle(Base):\n    pass\n\n\nclass Low(Middle):\n    pass\n\n\nclass Parent(Low, Other):\n    pass\n", "Base.make:Method"),
    ],
    ids=["a class attribute hides a base's method", "None hides it too", "a base's base before the next base"],
)
def test_the_first_class_in_pythons_order_that_binds_the_name_answers(tmp_path, classes, runs):
    head = "class Box:\n    pass\n\n\nclass Base:\n    def make(this):\n        return 1\n\n\nclass Other:\n    def make(this):\n        return 2\n\n\n"
    graph = _build(tmp_path, {"own": f"{head}{classes}\n    def go(this):\n        return this.make()\n"})
    assert set(_calls(graph, "own.py:Parent.go:Method")) == ({f"own.py:{runs}"} if runs else set())


def test_the_name_of_a_class_methods_class_is_not_looked_up_in_the_module(tmp_path):
    own = "from shop.decoy import cls\n\n\nclass Parent:\n    @classmethod\n    def go(klass):\n        return klass.run()\n\n\nclass Child(Parent):\n    @classmethod\n    def run(klass):\n        return 2\n"
    decoy = "class Decoy:\n    def run(self):\n        return 1\n\n\ncls = Decoy()\n"
    assert set(_calls(_build(tmp_path, {"own": own, "decoy": decoy}), "own.py:Parent.go:Method")) == {"own.py:Child.run:Method"}


def test_a_class_attribute_that_holds_a_class_builds_it(tmp_path):
    graph = _build(tmp_path, {"boxes": BOXES, "maker": MAKER})
    assert _calls(graph, "maker.py:Maker.make:Method") == {"boxes.py:Box:Class": ("override_dispatch", 0.6, 8)}
    assert set(_calls(graph, "boxes.py:Box:Class")) == {"boxes.py:Box.__init__:Method"}


@pytest.mark.parametrize(
    ("sub", "built"),
    [
        ("class Sub(Maker):\n    box_class = Crate\n", {"Box", "Crate"}),
        ("class Sub(Maker):\n    pass\n", {"Box"}),
        ("class Sub(Maker):\n    box_class = make_box\n", {"Box"}),
        ("class Sub(Maker):\n    box_class = None\n", {"Box"}),
    ],
    ids=["another class", "not set again", "a function", "None"],
)
def test_a_subclass_that_sets_the_attribute_again(tmp_path, sub, built):
    graph = _build(tmp_path, {"boxes": BOXES, "maker": f"{MAKER}\n\n{sub}"})
    assert set(_calls(graph, "maker.py:Maker.make:Method")) == {f"boxes.py:{name}:Class" for name in built}


@pytest.mark.parametrize(
    ("holder", "built"),
    [("make_box", set()), ("Box()", set()), ("Box", {"boxes.py:Box:Class"})],
    ids=["a function", "an instance", "a class, on the base"],
)
def test_what_an_attribute_of_a_base_holds(tmp_path, holder, built):
    maker = f"from shop.boxes import Box, make_box\n\n\nclass Base:\n    box_class = {holder}\n\n\nclass Maker(Base):\n    def make(self):\n        return self.box_class(3)\n"
    assert set(_calls(_build(tmp_path, {"boxes": BOXES, "maker": maker}), "maker.py:Maker.make:Method")) == built


HELD = {
    "a class of the same function": (
        "from shop.boxes import Box\n\n\ndef build():\n    class Box:\n        pass\n\n    class Maker:\n        box_class = Box\n\n        def make(self):\n            return self.box_class()\n",
        "maker.py:build.Maker.make:Method",
        {"maker.py:build.Box:Class"},
    ),
    "a class of the class body": (
        "from shop.boxes import Box\n\n\nclass Maker:\n    class Box:\n        pass\n\n    box_class = Box\n\n    def make(self):\n        return self.box_class()\n",
        "maker.py:Maker.make:Method",
        {"maker.py:Maker.Box:Class"},
    ),
    "the imported one, in a class of its name": (
        "from shop.boxes import Crate\n\n\nclass Engine:\n    def make(self):\n        return self.box_class()\n\n\nclass Crate(Engine):\n    box_class = Crate\n",
        "maker.py:Engine.make:Method",
        {"boxes.py:Crate:Class"},
    ),
    "the imported one, a nested class of its name coming later": (
        "from shop.boxes import Box\n\n\nclass Maker:\n    box_class = Box\n\n    class Box:\n        pass\n\n    def make(self):\n        return self.box_class()\n",
        "maker.py:Maker.make:Method",
        {"boxes.py:Box:Class"},
    ),
    "a nested class, the attribute set before and after it": (
        "from shop.boxes import Box\n\n\nclass Maker:\n    box_class = None\n\n    class Box:\n        pass\n\n    box_class = Box\n\n    def make(self):\n        return self.box_class()\n",
        "maker.py:Maker.make:Method",
        {"maker.py:Maker.Box:Class"},
    ),
    "the imported one, a declaration below a nested class of its name": (
        "from shop.boxes import Box\n\n\nclass Maker:\n    box_class = Box\n\n    class Box:\n        pass\n\n    box_class: type[Box]\n\n    def make(self):\n        return self.box_class()\n",
        "maker.py:Maker.make:Method",
        {"boxes.py:Box:Class"},
    ),
    "a nested class, only declared below it": (
        "from shop.boxes import Box\n\n\nclass Maker:\n    class Box:\n        pass\n\n    box_class: type[Box]\n\n    def make(self):\n        return self.box_class()\n",
        "maker.py:Maker.make:Method",
        {"maker.py:Maker.Box:Class"},
    ),
    "a class inside a nested one": (
        "class Maker:\n    class Inner:\n        class Box:\n            pass\n\n    box_class = Inner.Box\n\n    def make(self):\n        return self.box_class()\n",
        "maker.py:Maker.make:Method",
        {"maker.py:Maker.Inner.Box:Class"},
    ),
    "a nested class with a combining mark in its name": (
        "class Bo\u0302x:\n    pass\n\n\nclass Maker:\n    class Bo\u0302x:\n        pass\n\n    box_class = Bo\u0302x\n\n    def make(self):\n        return self.box_class()\n",
        "maker.py:Maker.make:Method",
        {"maker.py:Maker.Bo\u0302x:Class"},
    ),
    "the imported one, with a stand-in for when it cannot be": (
        "import sys\n\nif sys.version_info:\n    from shop.boxes import Box\nelse:\n\n    class Box:\n        pass\n\n\nclass Maker:\n    box_class = Box\n\n    def make(self):\n        return self.box_class()\n",
        "maker.py:Maker.make:Method",
        {"boxes.py:Box:Class"},
    ),
    "a class of the module that replaces the imported one": (
        "from shop.boxes import Box\n\n\nclass Box(Box):\n    pass\n\n\nclass Maker:\n    box_class = Box\n\n    def make(self):\n        return self.box_class()\n",
        "maker.py:Maker.make:Method",
        {"maker.py:Box:Class"},
    ),
    "its own class, declared": (
        'class Tree:\n    tree_class: type["Tree"]\n\n    def make(self):\n        return self.tree_class()\n',
        "maker.py:Tree.make:Method",
        {"maker.py:Tree:Class"},
    ),
    "a class of the module, further up": (
        "class Box:\n    pass\n\n\nclass Maker:\n    box_class = Box\n\n    def make(self):\n        return self.box_class()\n",
        "maker.py:Maker.make:Method",
        {"maker.py:Box:Class"},
    ),
}


@pytest.mark.parametrize(("maker", "caller", "built"), HELD.values(), ids=HELD)
def test_the_class_held_is_the_one_its_scope_sees(tmp_path, maker, caller, built):
    assert set(_calls(_build(tmp_path, {"boxes": BOXES, "maker": maker}), caller)) == built


@pytest.mark.parametrize(
    ("again", "built"),
    [
        ("box_class = None", set()),
        ("box_class = lambda size: size", set()),
        ("box_class: object = None", set()),
        ("from shop.boxes import make_box as box_class", set()),
        ("other = None", {"boxes.py:Box:Class"}),
    ],
    ids=["None", "a lambda", "an annotated None", "an import", "another name"],
)
def test_a_class_that_sets_the_attribute_again_hides_its_bases(tmp_path, again, built):
    maker = f"from shop.boxes import Box\n\n\nclass Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    {again}\n\n    def make(self):\n        box_class = 1\n        return self.box_class(3)\n"
    assert set(_calls(_build(tmp_path, {"boxes": BOXES, "maker": maker}), "maker.py:Maker.make:Method")) == built


@pytest.mark.parametrize(
    "declared",
    ["type[Box] | None = None", "type[Box] = Box", "'type[Box] | None' = None", "Type[Box] | None = None", "type[Box] | Box = Box"],
)
@pytest.mark.parametrize("holder", ["Maker", "Base"])
def test_a_declared_class_is_built_in_each_way_of_writing_it(tmp_path, declared, holder):
    lines = {"Base": "    pass", "Maker": "    pass"} | {holder: f"    box_class: {declared}"}
    maker = f"from typing import Type\n\nfrom shop.boxes import Box\n\n\nclass Base:\n{lines['Base']}\n\n\nclass Maker(Base):\n{lines['Maker']}\n\n    def make(self):\n        return self.box_class(3)\n"
    assert set(_calls(_build(tmp_path, {"boxes": BOXES, "maker": maker}), "maker.py:Maker.make:Method")) == {"boxes.py:Box:Class"}


@pytest.mark.parametrize(
    ("bases", "built"),
    [
        (
            "class Far:\n    box_class = Box\n\n\nclass One(Far):\n    pass\n\n\nclass Two:\n    box_class = None\n\n\nclass Maker(One, Two):\n",
            {"Box"},
        ),
        (
            "class Far:\n    box_class = Box\n\n\nclass One(Far):\n    pass\n\n\nclass Two:\n    box_class = None\n\n\nclass Maker(Two, One):\n",
            set(),
        ),
        (
            "class Far:\n    box_class = Box\n\n\nclass One(Far):\n    pass\n\n\nclass Two(Far):\n    box_class = Crate\n\n\nclass Maker(One, Two):\n",
            {"Crate"},
        ),
        (
            "class One:\n    box_class = Box\n\n\nclass Two:\n    box_class = Crate\n\n\nclass Mid(One, Two):\n    pass\n\n\nclass Maker(Mid, One):\n",
            {"Box"},
        ),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    if TYPE_CHECKING:\n        box_class: type[Box]\n\n", {"Box"}),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    if TYPE_CHECKING:\n        box_class = None\n\n", {"Box"}),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    other = box_class = None\n\n", set()),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    box_class: object\n\n", {"Box"}),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    def swap(self):\n        self.box_class = Crate(1)\n\n", {"Box"}),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    box_class = 1\n    del box_class\n\n", {"Box"}),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    for box_class in ():\n        pass\n\n", {"Box"}),
        (
            "class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    other = Crate\n    box_class = None\n    del other.box_class\n\n",
            set(),
        ),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    box_class: type[Crate]\n\n", {"Box", "Crate"}),
        (
            "class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    def swap(self, other: type[Crate]):\n        self.box_class = other\n\n",
            {"Box", "Crate"},
        ),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    box_class = Crate\n    del box_class\n\n", {"Box", "Crate"}),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    box_class: type[Crate] = Crate\n\n", {"Crate"}),
        ("class Base:\n    box_class = Box\n\n\nclass Maker(Base):\n    box_class = Crate(1)\n\n", set()),
    ],
    ids=[
        "a later base sets it",
        "an earlier base sets it",
        "a diamond",
        "a base named again further down",
        "only declared, in a branch",
        "set in a branch",
        "set in a chain",
        "only declared",
        "set by a method",
        "set and deleted",
        "set by a loop that may not run",
        "set, and deleted on something else",
        "declared as another class",
        "set to another class by a method",
        "set to another class and deleted",
        "declared as another class and set",
        "set to an object",
    ],
)
def test_a_base_is_hidden_only_by_what_python_finds_before_it(tmp_path, bases, built):
    maker = f"from typing import TYPE_CHECKING\n\nfrom shop.boxes import Box, Crate\n\n\n{bases}    def make(self):\n        return self.box_class(3)\n"
    assert set(_calls(_build(tmp_path, {"boxes": BOXES, "maker": maker}), "maker.py:Maker.make:Method")) == {
        f"boxes.py:{b}:Class" for b in built
    }


@pytest.mark.parametrize("maybe", [False, True], ids=["set in every class or not at all", "also declared, deleted or set by a method"])
def test_a_held_class_is_the_one_python_finds_in_any_hierarchy(tmp_path, maybe):
    settings = ["{0} = Box", "{0} = Crate", "{0} = None", "pass", "pass"]
    if maybe:  # Python's class is found, and another one may be
        settings += [
            "{0}: type[Crate]",
            "{0} = Crate\n    del {0}",
            "{0} = 1\n    del {0}",
            "def set_{0}(self, c: type[Crate]):\n        self.{0} = c",
        ]
    rng, attrs, lines, tops = random.Random(7), [f"box_{n}" for n in range(12)], [], []
    while len(tops) < 150:
        names = [f"H{len(tops)}_{i}" for i in range(rng.randint(5, 7))]
        drawn = []
        for i, name in enumerate(names):
            bases = rng.sample(names[:i], min(i, rng.randint(0, 3)))
            held = ["    " + rng.choice(settings).format(attr) for attr in attrs]
            drawn += [f"class {name}({', '.join(bases)}):", *held, "    pass"]
        try:
            exec("\n".join(drawn), {"Box": 1, "Crate": 2})
        except TypeError:  # Python has no order for these bases
            continue
        lines += drawn + [f"    def make_{attr}(self):\n        return self.{attr}(3)" for attr in attrs]
        tops.append(names[-1])
    python = {"Box": "Box", "Crate": "Crate"}
    exec("\n".join(lines), python)
    maker = "from shop.boxes import Box, Crate\n\n\n" + "\n".join(lines) + "\n"
    built: dict[str, set[str]] = {}
    for e in _build(tmp_path, {"boxes": BOXES, "maker": maker}).iter_edges():
        if e.type == "CALLS" and ".make_box_" in e.source_id:
            built.setdefault(e.source_id.split(":")[1], set()).add(e.target_id.split(":")[1])
    wrong = {}
    for call, top, attr in ((f"{top}.make_{attr}", top, attr) for top in tops for attr in attrs):
        held = getattr(python[top], attr, None)
        expected, got = {held} if held else set(), built.get(call, set())
        if not expected <= got if maybe else expected != got:
            wrong[call] = (held, got)
    assert built and wrong == {}


def test_a_private_name_is_the_classs_own(tmp_path):
    """Python stores ``__write`` as ``_Storage__write``: no subclass can answer it, an attribute of the class can."""
    storage = "from shop.boxes import Box\n\n\nclass Storage:\n    __box = Box\n\n    def save(self, name):\n        self.__box(1)\n        return self.__write(name)\n"
    disk = DISK.replace("_write", "__write") + "\n    __box = Storage\n"
    graph = _build(tmp_path, {"boxes": BOXES, "storage": storage, "disk": disk})
    assert set(_calls(graph, "storage.py:Storage.save:Method")) == {"boxes.py:Box:Class"}


def _writer(files: dict[str, str]) -> Callable[[Repo], None]:
    def write(repo: Repo) -> None:
        for path, text in files.items():
            repo.write(f"shop/{path}.py", text)

    return write


def test_an_incremental_build_gives_the_edges_a_full_one_does(tmp_path):
    """Each step edits one file, never the one that makes the call."""
    steps = run_replay(
        tmp_path,
        [
            ("no subclass yet", _writer({"__init__": "", "storage": STORAGE, "boxes": BOXES, "maker": MAKER, "note": "X = 1\n"})),
            ("a subclass comes", _writer({"disk": DISK})),
            ("one below it comes", _writer({"cached": MEMORY})),
            ("an unrelated edit", _writer({"note": "X = 2\n"})),
            (
                "another class held",
                _writer(
                    {"sub": "from shop.boxes import Crate\nfrom shop.maker import Maker\n\n\nclass Sub(Maker):\n    box_class = Crate\n"}
                ),
            ),
            ("the method goes", _writer({"disk": DISK.replace("_write", "_other")})),
            ("the base gets it", _writer({"storage": STORAGE + "\n    def _write(self, name):\n        return 0\n"})),
        ],
    )
    save, make = "storage.py:Storage.save:Method", "maker.py:Maker.make:Method"
    found = [({t.split(":")[1] for t in _calls(s.full, save)}, {t.split(":")[1] for t in _calls(s.full, make)}) for s in steps]
    assert [f[0] for f in found] == [
        set(), {"Disk._write"}, {"Disk._write", "Cached._write"}, {"Disk._write", "Cached._write"}, {"Disk._write", "Cached._write"},
        {"Cached._write"}, {"Storage._write", "Cached._write"},
    ]  # fmt: skip
    assert found[3][1] == {"Box"} and found[4][1] == {"Box", "Crate"}
    for step in steps[1:]:
        assert step.incremental_path_taken, step.name
        assert not {k for k in step.diff.missing_edges | step.diff.stale_edges if k[2] == "CALLS"}, step.name


def test_a_long_chain_of_classes_is_searched_to_its_end(tmp_path):
    chain = "".join(f"\n\nclass C{i}(C{i - 1}):\n    pass\n" for i in range(1, 700))
    maker = f"from shop.boxes import Box\n\n\nclass C0:\n    box_class = Box\n{chain}\n\nclass Last(C699):\n    def make(self):\n        return self.box_class()\n"
    graph = _build(tmp_path, {"boxes": BOXES, "maker": maker})
    assert set(_calls(graph, "maker.py:Last.make:Method")) == {"boxes.py:Box:Class"}


FORMS = "class Form:\n    pass\n\n\nclass LoginForm(Form):\n    pass\n"
FORM_TEST = "from shop.forms import Form\n\n\nclass TestForm:\n    form_class = Form\n\n    def test_empty(self):\n        assert self.form_class()\n"


@pytest.mark.parametrize(
    "files",
    [
        {"shop/forms.py": FORMS, "tests/test_forms.py": FORM_TEST},
        {"shop/forms.py": FORMS, "shop/views.py": "from shop.forms import Form\n\n\nclass View:\n    form_class = Form\n\n    def get(self):\n        return self.form_class()\n\n\nView().get()\n",
          "tests/test_forms.py": "from shop.forms import Form\n\n\ndef test_form():\n    assert Form()\n"},
        {"shop/forms.py": FORMS, "shop/views.py": "from shop.forms import LoginForm\n\nprint(LoginForm())\n",
          "tests/test_forms.py": "from shop.forms import Form\n\n\ndef test_form():\n    assert Form()\n"},
        {"shop/forms.py": FORMS, "shop/registry.py": "from shop.forms import Form\n\nFORMS = [Form]\n", "shop/test_support/base.py": FORM_TEST.replace("TestForm", "FormCase").replace("test_empty", "build") + "\n\nFormCase().build()\n"},
    ],
    ids=["a test holds it, production extends it", "production holds it, a test builds it", "a test builds it, production extends it",
         "a helper in a test folder holds it"],
)  # fmt: skip
def test_dead_code_reads_a_class_an_attribute_holds(tmp_path, files):
    """A test that holds the class must not turn it into "only reachable through test files"; production that does, uses it."""
    graph = build_python_graph(tmp_path, {"shop/__init__.py": "", "tests/__init__.py": "", **files})
    assert dead_status(graph, "shop/forms.py:Form:Class") == "alive"


@pytest.mark.parametrize("stars", ["*", "**"])
def test_a_method_whose_only_parameter_is_a_typed_star_does_not_end_the_build(tmp_path, stars):
    """``def join(*parts: str)`` of a class. The name is the method's own too, so a call to it is none of the function
    that the module calls the same."""
    code = f"def parts():\n    return 1\n\n\nclass Path:\n    @staticmethod\n    def join({stars}parts: str):\n        return parts()\n"
    graph = _build(tmp_path, {"path": code})
    assert not _calls(graph, "path.py:Path.join:Method")
    untyped = _build(tmp_path / "untyped", {"path": code.replace(": str)", ")")})
    assert not _calls(untyped, "path.py:Path.join:Method")
