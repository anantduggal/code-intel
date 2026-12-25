"""An update reads a file again when an edited one says something else to it than before, and only then.

What a file says to others is its symbols, its imports, and answers from its text: what a function without a written result returns, what a
class binds. The answers are kept with the graph, and an edited file is asked the same again (pipeline.call_tracer, ``FileAnswers``)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from code_intel.tests.differential import Repo, build, run_replay, stored_db_diff
from pipeline import call_tracer

CART = '''"""Carts."""
from typing import Union

from shop.base import Base, Item, Other
from shop.names import label

ANY = Union[Item, None]
NEW = Item()


def add(first, second):
    result = first + second
    return result


class Cart(Base):
    kind = Item
    line: Item

    def total(self) -> Item:
        found = Item()
        return found

    def made(self):
        item = Item()
        return item

    @property
    def first(self) -> Item:
        return self.line

    def plain(self, x):
        y = add(x, 1)
        return y


def make():
    return Cart()
'''
FILES = {
    "shop/base.py": "class Item:\n    def run(self): return 1\n\n\nclass Other:\n    def run(self): return 2\n\n\nclass Base:\n    def low(self): return Item()\n",
    "shop/names.py": "def label(): return 'a'\n\n\ndef other_label(): return 'b'\n",
    "shop/cart.py": CART,
    "app/result.py": "from shop.cart import Cart\n\n\ndef use(cart: Cart): return cart.total().run()\n",
    "app/body.py": "from shop.cart import make\n\n\ndef use(): return make().made().run()\n",
    "app/first.py": "from shop.cart import Cart\n\n\ndef use(cart: Cart): return cart.first.run()\n",
    "app/field.py": "from shop.cart import Cart\n\n\ndef use(cart: Cart): return cart.line.run()\n",
    "app/kind.py": "from shop.cart import Cart\n\n\nclass Late(Cart):\n    def use(self): return self.kind().run()\n",
    "app/low.py": "from shop.cart import Cart\n\n\ndef use(cart: Cart): return cart.low().run()\n",
    "app/alias.py": "from shop.cart import ANY\n\n\ndef use(item: ANY): return item.run()\n",
    "app/value.py": "from shop.cart import NEW\n\n\ndef use(): return NEW.run()\n",
    "app/through.py": "from shop.cart import label\n\n\ndef use(): return label()\n",
    "app/star.py": "from shop.cart import *\n\n\ndef use(): return make().total(), label()\n",
    "app/plain.py": "from shop.cart import Cart, add\n\n\ndef use(cart: Cart): return cart.plain(1), add(1, 2)\n",
}
NOTHING_NEW = {
    "a line in a function": ("result = first + second", "result = second + first"),
    "one line more in a function above all others": ("    result = first", "    print(first)\n    result = first"),
    "one line more at the top": ('"""Carts."""\n', '"""Carts."""\n# a comment\n'),
    "another local, in a function whose result is read from its body": (
        "        item = Item()",
        "        size = Other()\n        item = Item()",
    ),
    "an import more": ("from typing import Union\n", "import os\nfrom typing import Union\n"),
    "a helper more": ("def make():\n    return Cart()", "def make():\n    return Cart()\n\n\ndef _quite_new(): return 1"),
    "an import in a function": ("    result = first + second", "    import os\n    result = first + second"),
    "another text about it": ('"""Carts."""', '"""What a customer has put into it."""'),
}
SOMETHING_NEW = {
    "a written result": ("def total(self) -> Item", "def total(self) -> Other"),
    "a result that its body gives": ("        item = Item()", "        item = Other()"),
    "a base": ("class Cart(Base)", "class Cart(Other)"),
    "a parameter": ("def plain(self, x)", "def plain(self, x, z=1)"),
    "a decorator": ("    @property\n", ""),
    "a class attribute": ("kind = Item", "kind = Other"),
    "the type of a field": ("line: Item", "line: Other"),  # its name is one that our own records use for a place
    "a type with a name": ("Union[Item, None]", "Union[Other, None]"),
    "a value of the module": ("NEW = Item()", "NEW = Other()"),
    "where an import leads": ("import label", "import other_label as label"),
    "the names for a star import": ('"""Carts."""\n', '"""Carts."""\n__all__ = ["Cart"]\n'),
    "a method less": ("def made(self)", "def was_made(self)"),
    "a method more, in front of one of the base": ("    def made(self)", "    def low(self): return Other()\n\n    def made(self)"),
    "a function under a name of another": ("def make():\n    return Cart()", "def make():\n    return Cart()\n\n\ndef label(): return 'c'"),
}


def _edited(old: str, new: str) -> str:
    assert CART.count(old) == 1
    return CART.replace(old, new)


@pytest.fixture
def read(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The files whose calls were read, in order."""
    found: list[str] = []
    real = call_tracer._extract_calls_from_file
    monkeypatch.setattr(call_tracer, "_extract_calls_from_file", lambda path, *more: found.append(path) or real(path, *more))
    return found


def _first_build(tmp_path: Path) -> tuple[Repo, Path]:
    repo, db = Repo(tmp_path / "repo"), tmp_path / "graph" / "graph.db"
    for path, text in FILES.items():
        repo.write(path, text)
    repo.commit("first")
    build(repo.path, db, incremental=False)
    return repo, db


@pytest.mark.parametrize("edit", NOTHING_NEW)
def test_an_edit_that_says_nothing_else_to_others_reads_the_edited_file_alone(tmp_path: Path, read: list[str], edit: str) -> None:
    repo, db = _first_build(tmp_path)
    edited = _edited(*NOTHING_NEW[edit])
    for text in (edited, edited + "\n\n# the end\n"):  # what is kept after one update serves the next
        repo.write("shop/cart.py", text)
        read.clear()
        build(repo.path, db, incremental=True)
        assert read == ["shop/cart.py"]
        fresh = tmp_path / "fresh" / "graph.db"
        build(repo.path, fresh, incremental=False)
        assert stored_db_diff(db, fresh) == ""


def test_an_edit_that_says_something_else_has_its_readers_read_and_equals_a_full_build(tmp_path: Path, read: list[str]) -> None:
    steps = []
    for name, (old, new) in SOMETHING_NEW.items():
        steps += [(name, _writer(_edited(old, new))), (f"{name}, back", _writer(CART))]
    done = run_replay(tmp_path, steps, initial_files=FILES)
    assert all(step.incremental_path_taken for step in done)
    assert [(step.name, step.db_diff) for step in done if step.db_diff] == []


@pytest.mark.parametrize("edit", SOMETHING_NEW)
def test_each_of_these_edits_is_told_to_others(tmp_path: Path, read: list[str], edit: str) -> None:
    repo, db = _first_build(tmp_path)
    repo.write("shop/cart.py", _edited(*SOMETHING_NEW[edit]))
    read.clear()
    build(repo.path, db, incremental=True)
    assert len(read) > 1


def _writer(text: str) -> Any:
    return lambda repo: repo.write("shop/cart.py", text)
