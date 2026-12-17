"""A decorated def's name holds what its outermost decorator returns.

``@group(...) def cli`` makes ``cli`` the ``R`` of the decorator factory's ``Callable[..., R]`` return type (click's
``Union[Group, Callable[[F], Group]]`` included), and ``@d def f`` makes ``f`` what ``d`` returns, so ``cli.invoke()``
and ``@cli.result_callback()`` call that class's methods, at module level and in a def. Decorators apply from the
bottom up: the outermost one decides. A decorator with no declared return type leaves the name a plain function.
"""

from __future__ import annotations

from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, call_pairs

REGISTRY = (
    "from typing import Callable, TypeVar, Union\n\n"
    "F = TypeVar('F')\n\n\n"
    "class Hook:\n"
    "    def run(self):\n        return 1\n\n"
    "    def after(self):\n        return lambda f: f\n\n\n"
    "class Note:\n"
    "    def run(self):\n        return 2\n\n\n"
    "def hook(name: str = '') -> Callable[[F], Hook]:\n    return lambda f: Hook()\n\n\n"
    "def either(name=None) -> Union[Hook, Callable[[F], Union[Hook, F]]]:\n    return lambda f: Hook()\n\n\n"
    "def as_hook(f) -> Hook:\n    return Hook()\n\n\n"
    "def as_note(f) -> Note:\n    return Note()\n\n\n"
    "def untyped(f):\n    return f\n"
)
RUN, AFTER, NOTE_RUN = "shop/registry.py:Hook.run:Method", "shop/registry.py:Hook.after:Method", "shop/registry.py:Note.run:Method"


def _pairs(tmp_path: Path, flow: str) -> set[tuple[str, str]]:
    files = {"shop/__init__.py": "", "shop/registry.py": REGISTRY, "shop/flow.py": flow}
    return call_pairs(build_python_graph(tmp_path, files, dead_code=False))


def test_a_decorator_factory_s_callable_return(tmp_path: Path) -> None:
    flow = "from shop.registry import hook\n\n\n@hook('save')\ndef on_save():\n    pass\n\n\ndef fire():\n    return on_save.run()\n"
    assert ("shop/flow.py:fire:Function", RUN) in _pairs(tmp_path, flow)


def test_a_decorator_on_a_decorated_name_at_module_level(tmp_path: Path) -> None:
    flow = "from shop.registry import hook\n\n\n@hook('save')\ndef on_save():\n    pass\n\n\n@on_save.after()\ndef later():\n    pass\n"
    assert ("shop/flow.py:flow.py:File", AFTER) in _pairs(tmp_path, flow)


def test_a_union_with_a_callable_as_click_declares_it_inside_a_def(tmp_path: Path) -> None:
    flow = (
        "from shop.registry import either\n\n\n"
        "def fire():\n"
        "    @either()\n"
        "    def local():\n"
        "        pass\n\n"
        "    @local.after()\n"
        "    def later():\n"
        "        pass\n\n"
        "    return local.run()\n"
    )
    pairs = _pairs(tmp_path, flow)
    assert {("shop/flow.py:fire:Function", RUN), ("shop/flow.py:fire:Function", AFTER)} <= pairs


def test_a_bare_decorator_s_return(tmp_path: Path) -> None:
    flow = "from shop.registry import as_hook\n\n\n@as_hook\ndef saved():\n    pass\n\n\ndef fire():\n    return saved.run()\n"
    assert ("shop/flow.py:fire:Function", RUN) in _pairs(tmp_path, flow)


def test_the_outermost_decorator_decides(tmp_path: Path) -> None:
    flow = (
        "from shop.registry import as_hook, as_note\n\n\n"
        "@as_note\n@as_hook\ndef stacked():\n    pass\n\n\n"
        "def fire():\n    return stacked.run()\n"
    )
    pairs = _pairs(tmp_path, flow)
    assert ("shop/flow.py:fire:Function", NOTE_RUN) in pairs and ("shop/flow.py:fire:Function", RUN) not in pairs


def test_an_untyped_decorator_leaves_a_plain_function(tmp_path: Path) -> None:
    flow = "from shop.registry import untyped\n\n\n@untyped\ndef run():\n    pass\n\n\ndef fire():\n    return run.run()\n"
    pairs = _pairs(tmp_path, flow)
    assert not any(s == "shop/flow.py:fire:Function" and t in (RUN, NOTE_RUN) for s, t in pairs)
