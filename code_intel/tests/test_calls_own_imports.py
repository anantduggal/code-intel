"""An import that stands in a function counts in that function, before the file's, and in no other."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.constants import MAY_RUN, EdgeType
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


API = "from shop.tax import rate\n\n\ndef price():\n    return rate()\n"
MOVED = "def price():\n    from shop.tax import rate\n    return rate()\n"
GLOBAL = "def price():\n    global rate\n    from shop.tax import rate\n    return rate()\n"


def test_what_one_function_imports_no_other_file_finds_in_the_module(tmp_path: Path) -> None:
    """``hasattr(api, "rate")`` is False after the move, unless the function declares the name ``global``."""
    files = {"shop/__init__.py": "", "shop/tax.py": "def rate(): ...\n", "shop/api.py": API}
    steps = run_replay(
        tmp_path,
        [("moved", lambda repo: repo.write("shop/api.py", MOVED)), ("global", lambda repo: repo.write("shop/api.py", GLOBAL))],
        initial_files=files | {"desk.py": "from shop import api\n\n\ndef use():\n    return api.rate()\n"},
    )
    rate = {("shop/tax.py:rate", 1.0)}
    assert [_uses(step.full, "desk.py:use:Function") for step in steps] == [set(), rate]
    assert all(_uses(step.full, "shop/api.py:price:Function") == rate for step in steps)
    assert [step.name for step in steps if step.db_diff] == []


LAZY = "def __getattr__(name):\n    if name == 'rate':\n        from shop.tax import rate\n        return rate\n    raise AttributeError(name)\n"
BY_A_HELPER = "def _load(name):\n    from shop.tax import rate\n    return rate\n\n\ndef __getattr__(name):\n    return _load(name)\n"


@pytest.mark.parametrize("lazy", [LAZY, BY_A_HELPER], ids=["itself", "by a helper"])
@pytest.mark.parametrize("module", ["shop/__init__.py", "shop/api.py"])
@pytest.mark.parametrize(
    "use", ["import {m}\n\n\ndef use():\n    return {m}.rate()\n", "import {m} as m\n\n\ndef use():\n    return m.rate(), m.other()\n"]
)
def test_a_module_gives_what_its_own_getattr_imports(tmp_path: Path, lazy: str, module: str, use: str) -> None:
    """PEP 562: Python asks it for each name that the module lacks. Which it gives for a name only running it shows."""
    files = {"shop/__init__.py": "", "shop/tax.py": "def rate(): ...\n\n\ndef other(): ...\n", module: lazy}
    desk = use.replace("{m}", module.removesuffix(".py").removesuffix("/__init__").replace("/", "."))
    graph = build_graph(tmp_path, files | {"desk.py": desk})
    assert _uses(graph, "desk.py:use:Function") == {("shop/tax.py:rate", MAY_RUN)}


VALUE = "class Cart:\n    def total(self): ...\n\n\ncart: Cart = Cart()\nother = Cart()\n"
TOTAL = ("shop/lib.py:Cart.total", 0.8)


@pytest.mark.parametrize(
    ("app", "desk", "found"),
    [
        ("def use():\n    from shop.lib import cart\n    return cart.total()\n", "", {TOTAL}),
        ("def use():\n    from shop.lib import other as cart\n    return cart.total()\n", "", {TOTAL}),
        ("def one():\n    from shop.lib import cart\n\n\ndef use():\n    return cart.total()\n", "", set()),
        ("def one():\n    from shop.lib import other as cart\n\n\ndef use():\n    return cart.total()\n", "", set()),
        ("def one():\n    from shop.lib import cart\n", "import app\n\n\ndef use():\n    return app.cart.total()\n", set()),
        ("def one():\n    global cart\n    from shop.lib import cart\n\n\ndef use():\n    return cart.total()\n", "", {TOTAL}),
    ],
    ids=["its own", "its own, renamed", "another's", "another's, renamed", "asked of the module", "global"],
)
def test_a_value_that_a_function_imports_has_its_type_there_alone(
    tmp_path: Path, app: str, desk: str, found: set[tuple[str, float]]
) -> None:
    graph = build_graph(tmp_path, {"shop/__init__.py": "", "shop/lib.py": VALUE, "app.py": app, "desk.py": desk})
    assert _uses(graph, "desk.py:use:Function" if desk else "app.py:use:Function") == found


@pytest.mark.parametrize("lazy", [LAZY, BY_A_HELPER], ids=["itself", "by a helper"])
@pytest.mark.parametrize(
    ("desk", "sure"),
    [
        ("from shop import rate\n\n\ndef use():\n    return rate.total()\n", MAY_RUN),
        ("import shop\n\n\ndef use():\n    return shop.rate.total()\n", MAY_RUN),
        ("def use():\n    from shop import rate as r\n    return r.total()\n", MAY_RUN),
    ],
    ids=["by name", "by attribute", "by name, in the function"],
)
def test_a_module_gives_a_value_that_its_own_getattr_imports(tmp_path: Path, lazy: str, desk: str, sure: float) -> None:
    """Its class is known there. In the module itself the name is nobody's: Python asks ``__getattr__`` for an attribute alone."""
    files = {"shop/tax.py": "class Rate:\n    def total(self): ...\n\n\nrate = Rate()\n", "desk.py": desk}
    graph = build_graph(tmp_path, files | {"shop/__init__.py": lazy + "\n\ndef inside():\n    return rate.total()\n"})
    assert _uses(graph, "desk.py:use:Function") == {("shop/tax.py:Rate.total", sure)}
    assert _uses(graph, "shop/__init__.py:inside:Function") == set()


@pytest.mark.parametrize("module", ["shop.a", "math"])
def test_a_name_that_another_function_imports_is_not_matched_by_its_spelling(tmp_path: Path, module: str) -> None:
    """Python knows no such name in ``use``, though the repository has one function that is called so."""
    code = f"def other():\n    from {module} import only\n    only()\n\n\ndef use():\n    only()\n"
    files = {"shop/__init__.py": "", "shop/a.py": "def only(): ...\n"}
    assert _uses(build_graph(tmp_path, files | {"app.py": code}), "app.py:use:Function") == set()


def test_the_import_of_a_library_is_the_files_although_a_function_imports_one_of_ours(tmp_path: Path) -> None:
    """``Node`` is tree_sitter's in the file, and ours in ``other`` alone."""
    code = "from math import price\nfrom queue import Cart\n\n\ndef other():\n    from shop.a import Cart, price\n    return price(), Cart()\n\n\ndef use(c: Cart):\n    return price()\n"
    graph = build_graph(tmp_path, SHOP | {"app.py": code})
    assert _uses(graph, "app.py:use:Function") == set()
    assert not [e for e in graph.get_edges(edge_type=EdgeType.USES_TYPE) if e.source_id == "app.py:use:Function" and "shop" in e.target_id]


def test_a_class_in_a_function_has_the_base_that_the_function_imports(tmp_path: Path) -> None:
    code = "def use():\n    from shop.a import Cart\n\n    class Mine(Cart): ...\n\n    return Mine().total()\n"
    assert (f"{A}Cart.total", 0.8) in _uses(build_graph(tmp_path, SHOP | {"app.py": code}), "app.py:use:Function")


def test_a_type_that_a_body_writes_is_the_one_that_it_imports(tmp_path: Path) -> None:
    code = "class Box:\n    def __init__(self, c):\n        from shop.a import Cart\n        self.c: Cart = c\n\n\ndef use(c: 'Cart'):\n    from shop.a import Cart\n"
    graph = build_graph(tmp_path, SHOP | {"app.py": code})
    types = {(e.source_id, e.target_id) for e in graph.get_edges(edge_type=EdgeType.USES_TYPE) if e.source_id.startswith("app.py:")}
    assert ("app.py:Box.__init__:Method", f"{A}Cart:Class") in types
    assert ("app.py:use:Function", f"{A}Cart:Class") not in types
