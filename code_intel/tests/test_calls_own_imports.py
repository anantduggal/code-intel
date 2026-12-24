"""An import that stands in a function counts in that function, before the file's, and in no other."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph

SHOP = {
    "shop/__init__.py": "",
    "shop/a.py": "def price(): ...\n\n\nclass Cart:\n    def total(self): ...\n",
    "shop/b.py": "def price(): ...\n\n\nclass Cart:\n    def total(self): ...\n",
}
TOP = "from shop.b import Cart, price\nfrom shop import b as m\n\n\n"
A, B, MAY = "shop/a.py:", "shop/b.py:", 0.6
USES = {
    "its own, over the file's": ("def use():\n    from shop.a import price\n    return price()\n", {(f"{A}price", 1.0)}),
    "a library's, over the file's": ("def use():\n    from math import price\n    return price()\n", set()),
    "its own class": (
        "def use():\n    from shop.a import Cart\n    c = Cart()\n    return c.total()\n",
        {(f"{A}Cart", 1.0), (f"{A}Cart.total", 0.8)},
    ),
    "its own module": ("def use():\n    from shop import a as m\n    return m.price()\n", {(f"{A}price", 1.0)}),
    "a module by its path": ("def use():\n    import shop.a\n    return shop.a.price()\n", {(f"{A}price", 1.0)}),
    "a function that is handed over": ("def use(run):\n    from shop.a import price\n    return run(price)\n", {(f"{A}price", 1.0)}),
    "one package by two statements": (
        "def use():\n    import shop\n    import shop.a\n    return shop.a.price()\n",
        {(f"{A}price", 1.0)},
    ),
    "one of two": (
        "def use(x):\n    if x:\n        from shop.a import price\n    else:\n        from shop.b import price\n    return price()\n",
        {(f"{A}price", MAY), (f"{B}price", MAY)},
    ),
    "the file's again, by another name": ("def use():\n    from shop.b import price as cost\n    return cost()\n", {(f"{B}price", 1.0)}),
    "one of ours and a library's": (
        "def use():\n    try:\n        from shop.a import price\n    except ImportError:\n        from math import price\n    return price()\n",
        {(f"{A}price", MAY)},
    ),
    "that of another function": (
        "def other():\n    from shop.a import price\n    return price()\n\n\ndef use():\n    return price()\n",
        {(f"{B}price", 1.0)},
    ),
    "the file's, when the class body has another": (
        "class K:\n    from shop.a import price\n\n\ndef use():\n    return price()\n",
        {(f"{B}price", 1.0)},
    ),
    "a field that the file's class made": (
        "class K:\n    def __init__(self):\n        self.c = Cart()\n\n\ndef use(k: K):\n    from shop.a import Cart\n    Cart()\n    return k.c.total()\n",
        {(f"{A}Cart", 1.0), (f"{B}Cart.total", 0.8)},
    ),
}


def _uses(graph, caller: str) -> set[tuple[str, float]]:
    edges = [e for e in graph.get_edges(source_id=caller) if e.type in (EdgeType.CALLS, EdgeType.REFERENCES)]
    return {(e.target_id.rsplit(":", 1)[0], e.confidence) for e in edges if e.target_id.startswith("shop/")}


@pytest.mark.parametrize(("code", "links"), USES.values(), ids=USES)
def test_which_import_a_function_uses(tmp_path: Path, code: str, links: set[tuple[str, float]]) -> None:
    assert _uses(build_graph(tmp_path, SHOP | {"app.py": TOP + code}), "app.py:use:Function") == links


@pytest.mark.parametrize(
    ("top", "own"), [("from .a import Cart", "from shop.a import Cart"), ("from shop.a import Cart", "from .a import Cart")]
)
def test_one_module_in_two_spellings(tmp_path: Path, top: str, own: str) -> None:
    code = f"from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    {top}\n\n\ndef use():\n    {own}\n    return Cart()\n"
    assert _uses(build_graph(tmp_path, SHOP | {"shop/app.py": code}), "shop/app.py:use:Function") == {(f"{A}Cart", 1.0)}


def test_two_functions_that_import_one_name_from_two_modules(tmp_path: Path) -> None:
    code = (
        "def one():\n    from shop.a import price\n    return price()\n\n\ndef two():\n    from shop.b import price\n    return price()\n"
    )
    graph = build_graph(tmp_path, SHOP | {"app.py": code})
    assert [_uses(graph, f"app.py:{name}:Function") for name in ("one", "two")] == [{(f"{A}price", 1.0)}, {(f"{B}price", 1.0)}]


def test_a_function_inside_sees_the_import_of_the_one_around_it(tmp_path: Path) -> None:
    code = "def outer():\n    from shop.a import Cart, price\n\n    def inner(c: Cart):\n        c.total()\n        return price()\n\n    class Mine(Cart): ...\n\n    return inner, Mine\n"
    graph = build_graph(tmp_path, SHOP | {"app.py": TOP + code})
    assert _uses(graph, "app.py:outer.inner:Function") == {(f"{A}price", 1.0), (f"{A}Cart.total", 0.8)}
    assert [e.target_id for e in graph.get_edges(EdgeType.EXTENDS)] == [f"{A}Cart:Class"]


def test_a_name_of_python_stays_what_it_is_outside_of_the_function_that_imports_another(tmp_path: Path) -> None:
    code = "def one():\n    from shop.a import price as print\n    return print()\n\n\ndef two():\n    return print()\n"
    graph = build_graph(tmp_path, SHOP | {"app.py": code})
    assert [_uses(graph, f"app.py:{name}:Function") for name in ("one", "two")] == [{(f"{A}price", 1.0)}, set()]


def test_a_name_that_a_function_binds_for_the_whole_file(tmp_path: Path) -> None:
    code = "def load():\n    global price\n    from shop.a import price\n\n\ndef use():\n    return price()\n"
    assert _uses(build_graph(tmp_path, SHOP | {"app.py": code}), "app.py:use:Function") == {(f"{A}price", 1.0)}


CLASSES = {
    "a parameter": ("def use(c: Cart):\n    from shop.a import Cart\n    c.total()\n", B),
    "an element of a parameter": ("def use(cs: list[Cart]):\n    from shop.a import Cart\n    for c in cs:\n        c.total()\n", B),
    "a parameter that can be None": ("def use(c: Cart | None):\n    from shop.a import Cart\n    c.total()\n", B),
    "a parameter of the function around": (
        "def outer(c: Cart):\n    from shop.a import Cart\n\n    def use():\n        c.total()\n\n    return use\n",
        B,
    ),
    "a variable of the function around": (
        "def outer():\n    c = Cart()\n\n    def use():\n        from shop.a import Cart\n        c.total()\n\n    return use\n",
        B,
    ),
    "a variable of the file": ("c = Cart()\n\n\ndef use():\n    from shop.a import Cart\n    c.total()\n", B),
    "a variable with a written type": ("def use(x):\n    from shop.a import Cart\n    c: Cart = x\n    c.total()\n", A),
    "what another function says it returns": (
        "def make() -> Cart: ...\n\n\ndef use():\n    from shop.a import Cart\n    make().total()\n",
        B,
    ),
    "an element of what another function returns": (
        "def make() -> list[Cart]: ...\n\n\ndef use():\n    from shop.a import Cart\n    for c in make():\n        c.total()\n",
        B,
    ),
    "a type alias of the file": (
        "Item = Union[Cart, None]\n\n\ndef use(c: Item):\n    from shop.a import Cart\n    c.total()\n",
        B,
    ),
    "what another function makes and returns": (
        "def make():\n    from shop.a import Cart\n    return Cart()\n\n\ndef use():\n    make().total()\n",
        A,
    ),
    "a field": (
        "class T:\n    def __init__(self):\n        from shop.a import Cart\n        self.c = Cart()\n\n    def use(self):\n        self.c.total()\n",
        A,
    ),
    "a field that holds the class": (
        "class T:\n    def __init__(self):\n        from shop.a import Cart\n        self.k: type[Cart] = Cart\n\n"
        "    def use(self):\n        self.k().total()\n",
        A,
    ),
    "a field that is made over several lines": (
        "class T:\n    def __init__(self):\n        from shop import a as m\n        self.c = (m  # ours\n            .Cart())\n\n    def use(self):\n        self.c.total()\n",
        A,
    ),
    "a field set from a parameter": (
        "class T:\n    def __init__(self, c: Cart):\n        from shop.a import Cart\n        self.c = c\n\n    def use(self):\n        self.c.total()\n",
        B,
    ),
    "an element of a field": (
        "class T:\n    cs: list[Cart]\n\n    def use(self):\n        from shop.a import Cart\n        for c in self.cs:\n            c.total()\n",
        B,
    ),
    "a word of typing that the function imports, too": (
        "def use(cs: Iterator[Cart]):\n    from collections.abc import Iterator\n    for c in cs:\n        c.total()\n",
        B,
    ),
}


def _totals(graph) -> set[str]:
    """The files of the ``total`` that ``use`` calls."""
    edges = graph.get_edges(edge_type=EdgeType.CALLS)
    return {
        e.target_id.split("Cart")[0]
        for e in edges
        if e.target_id.endswith("Cart.total:Method") and ".use:" in f".{e.source_id.split(':', 1)[1]}"
    }


@pytest.mark.parametrize(("code", "where"), CLASSES.values(), ids=CLASSES)
def test_a_type_is_what_its_names_are_where_they_are_written(tmp_path: Path, code: str, where: str) -> None:
    """The file imports ``Cart`` from ``shop.b``, one function imports the ``Cart`` of ``shop.a``."""
    top = "from collections.abc import Iterator\nfrom typing import Union\n\n" + TOP
    assert _totals(build_graph(tmp_path, SHOP | {"app.py": top + code})) == {where}


MAKERS = {
    "returned": "def make():\n    from shop.a import Cart\n    return Cart()\n\n\ndef use():\n    make().total()\n",
    "kept in a field": CLASSES["a field"][0],
    "kept in a field of a class in a function": (
        "def outer():\n    from shop.a import Cart\n\n    class T:\n        def __init__(self):\n            self.c = Cart()\n\n"
        "        def use(self):\n            self.c.total()\n\n    return T\n"
    ),
}


@pytest.mark.parametrize("code", MAKERS.values(), ids=MAKERS)
def test_an_object_of_one_of_two_classes_that_functions_import_under_one_name(tmp_path: Path, code: str) -> None:
    other = "\n\ndef other():\n    from shop.b import Cart\n    return Cart()\n"
    assert _totals(build_graph(tmp_path, SHOP | {"app.py": code + other})) == {A}


def test_a_name_that_the_function_imports_is_not_the_variable_of_the_file(tmp_path: Path) -> None:
    code = "c = Cart()\n\n\ndef use():\n    from shop.a import c\n    c.total()\n"
    assert _totals(build_graph(tmp_path, SHOP | {"app.py": TOP + code})) == set()


LETTER = "\u01c3"  # of the languages with clicks; Python allows it in a name
WRITTEN = {
    "a text in a parameter's type": f"def use(c: Cart, click: Literal['{LETTER}']):\n    click.upper()\n    c.total()\n",
    "a text beside the class": f"def use(c: Annotated[Cart, '{LETTER}Kung']):\n    c.total()\n",
    "a class with a letter of its own": f"class K{LETTER}ung(Cart): ...\n\n\ndef use(c: K{LETTER}ung):\n    c.total()\n",
    "a letter and a digit": f"class K{LETTER}7(Cart): ...\n\n\ndef use(c: K{LETTER}7):\n    c.total()\n",
    "what a function returns": f"def click() -> Literal['{LETTER}']: ...\n\n\ndef use(c: Cart):\n    click().upper()\n    c.total()\n",
    "a field": f"class T:\n    sign: Literal['{LETTER}']\n    c: Cart\n\n    def use(self):\n        self.sign.upper()\n        self.c.total()\n",
}


@pytest.mark.parametrize(
    "own", ["", "def other():\n    from shop.a import Cart\n    return Cart()\n\n\n"], ids=["", "beside an own import"]
)
@pytest.mark.parametrize("code", WRITTEN.values(), ids=WRITTEN)
def test_any_letter_can_stand_in_a_type(tmp_path: Path, code: str, own: str) -> None:
    top = "from typing import Annotated, Literal\n" + TOP
    assert _totals(build_graph(tmp_path, SHOP | {"app.py": top + own + code})) == {B}


OPEN = {
    "a module that takes it from one of two": "try:\n    from shop.a import price\nexcept ImportError:\n    from shop.b import price\n",
    "through one more module": "from shop.either import price\n",
}


@pytest.mark.parametrize("compat", OPEN.values(), ids=OPEN)
def test_an_import_of_a_name_that_its_module_has_from_one_of_two(tmp_path: Path, compat: str) -> None:
    either = OPEN["a module that takes it from one of two"]
    code = "def use():\n    from compat import price\n    return price()\n"
    graph = build_graph(tmp_path, SHOP | {"shop/either.py": either, "compat.py": compat, "app.py": "from shop.b import price\n\n\n" + code})
    assert _uses(graph, "app.py:use:Function") == {(f"{A}price", MAY), (f"{B}price", MAY)}


def test_an_update_gives_the_links_a_full_build_does(tmp_path: Path) -> None:
    """No step edits the file that calls."""
    maker = "def make():\n    from shop.a import Cart\n    return Cart()\n"
    holder = "class T:\n    def __init__(self):\n        from shop.a import Cart\n        self.c = Cart()\n"
    user = "from holder import T\nfrom maker import make\n\n\ndef use(t: T):\n    make().total()\n    t.c.total()\n"

    def write(path: str, text: str):
        def apply(repo: Repo) -> None:
            repo.write(path, text)

        return apply

    steps = [
        ("the maker takes the other", write("maker.py", TOP + maker.replace("shop.a", "shop.b"))),
        ("the holder, too, some lines further down", write("holder.py", TOP + "N = 1\n\n\n" + holder.replace("shop.a", "shop.b"))),
        ("the maker takes the first again", write("maker.py", maker)),
        ("the holder, too", write("holder.py", TOP + holder)),
    ]
    beside = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}  # one changed file of a few would be built in full
    files = {**SHOP, "maker.py": TOP + maker, "holder.py": TOP + holder, "app.py": user, **beside}
    done = run_replay(tmp_path, steps, initial_files=files)
    assert [_totals(step.full) for step in done] == [{A, B}, {B}, {A, B}, {A}]
    for step in done:
        assert step.incremental_path_taken and not step.db_diff, step.name
