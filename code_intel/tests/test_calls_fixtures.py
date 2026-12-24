"""A test's parameter is what the pytest fixture of its name gives."""

from __future__ import annotations

import ast
import subprocess
import sys
from collections.abc import Callable

import pytest

from code_intel.constants import MAY_RUN, EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_graph, build_python_graph
from pipeline import py_fixtures
from pipeline.py_fixtures import FIXTURE

SHOP = """class Cart:
    def total(self): ...

    def line(self):
        return Line()


class Big(Cart):
    def total(self): ...


class Line:
    def total(self): ...
"""
TOP = "import unittest\nfrom unittest import mock\nfrom unittest.mock import patch\n\nimport pytest\n\nimport shop\nfrom shop import Big, Cart, Line\n\n\n"
CART = "@pytest.fixture\ndef cart():\n    return Cart()\n"
LINE = "@pytest.fixture\ndef cart():\n    return Line()\n"
TEST = "\n\ndef test_it(cart):\n    cart.total()\n"


def _calls(graph: KnowledgeGraph, name: str = "test_it") -> dict[str, float]:
    """The methods of shop.py that a test calls, each with the confidence."""
    edges = graph.get_edges(edge_type=EdgeType.CALLS)
    return {
        e.target_id.split(":")[1]: e.confidence
        for e in edges
        if e.source_id.split(":")[1].rsplit(".", 1)[-1] == name and e.target_id.startswith("shop.py") and not e.target_id.endswith(":Class")
    }


ONE = {"Cart.total": 0.8}
IN_ONE_FILE = {
    "returned": (CART + TEST, ONE),
    "yielded": (CART.replace("return", "yield") + TEST, ONE),
    "yielded inside a with": (
        "@pytest.fixture\ndef cart():\n    with Cart() as held:\n        yield held\n" + TEST,
        ONE,
    ),
    "a written result: a subclass can be there, too": (
        "@pytest.fixture\ndef cart() -> Cart:\n    return make()\n" + TEST,
        {"Cart.total": 0.8, "Big.total": 0.6},
    ),
    "a written result of a generator": (
        "from collections.abc import Iterator\n\n\n@pytest.fixture\ndef cart() -> Iterator[Line]:\n    yield make()\n" + TEST,
        {"Line.total": 0.8},
    ),
    "with arguments": (CART.replace("fixture", 'fixture(scope="module", params=[1, 2])') + TEST, ONE),
    "by the name that it says": (
        CART.replace("fixture", 'fixture(name="cart")').replace("def cart", "def _make_it") + TEST,
        ONE,
    ),
    "the decorator under a name of its own": ("from pytest import fixture as fx\n\n\n" + CART.replace("pytest.fixture", "fx") + TEST, ONE),
    "a mock first, then the fixture": (CART + "\n\n@patch('shop.make')\ndef test_it(made, cart):\n    cart.total()\n", ONE),
    "a patch that gives nothing": (CART + "\n\n@patch('shop.make', new=1)\ndef test_it(cart):\n    cart.total()\n", ONE),
    "a mark with the word in its name": (CART + "\n\n@pytest.mark.usefixtures('other')\ndef test_it(cart):\n    cart.total()\n", ONE),
    "a decorator that the file makes": (
        "module_fixture = pytest.fixture(scope='module')\n\n\n" + CART.replace("pytest.fixture", "module_fixture") + TEST,
        ONE,
    ),
    "of a package beside pytest": (
        "import pytest_asyncio\n\n\n" + CART.replace("pytest.fixture", "pytest_asyncio.fixture").replace("def", "async def") + TEST,
        ONE,
    ),
    "a fixture that takes a fixture": (CART + "\n\n@pytest.fixture\ndef line(cart):\n    return cart.line()\n\n\ndef test_it(line):\n    line.total()\n", {"Line.total": 0.8}),
    "of the class before that of the file": (
        LINE + "\n\nclass TestShop:\n    @pytest.fixture\n    def cart(self):\n        return Cart()\n\n    def test_it(self, cart):\n        cart.total()\n",
        ONE,
    ),
    "of a class above": (
        "class Base:\n    @pytest.fixture\n    def cart(self):\n        return Cart()\n\n\nclass TestShop(Base):\n    def test_it(self, cart):\n        cart.total()\n",
        ONE,
    ),
    "beside its own object": (
        CART + "\n\nclass TestShop:\n    @pytest.mark.slow\n    def test_it(self, cart):\n        self.helper()\n        cart.total()\n\n    def helper(self): ...\n",
        ONE,
    ),
    "in a function inside another test": (CART + "\n\ndef test_other(cart):\n    def test_it():\n        cart.total()\n\n    test_it()\n", ONE),
}  # fmt: skip


@pytest.mark.parametrize(("code", "links"), IN_ONE_FILE.values(), ids=IN_ONE_FILE)
def test_a_parameter_is_what_its_fixture_gives(tmp_path, code, links):
    assert _calls(build_python_graph(tmp_path, {"shop.py": SHOP, "tests/test_shop.py": TOP + code}, dead_code=False)) == links


NO_FIXTURE = {
    "no function of the name": TEST,
    "a function that is no fixture": "def cart():\n    return Cart()\n" + TEST,
    "values from parametrize": CART + TEST.replace("def test_it", '@pytest.mark.parametrize("n, cart", [(1, 2)])\ndef test_it'),
    "values from parametrize, as a list": CART + TEST.replace("def test_it", '@pytest.mark.parametrize(["cart"], [(2,)])\ndef test_it'),
    "a parameter with a default": CART + TEST.replace("(cart)", "(cart=None)"),
    "a mock from patch": CART + "\n\n@patch('shop.make')\ndef test_it(cart):\n    cart.total()\n",
    "a mock from patch.object": CART + "\n\n@mock.patch.object(shop, 'make')\ndef test_it(cart):\n    cart.total()\n",
    "a mock in a method": CART + "\n\nclass TestShop:\n    @patch('shop.make')\n    def test_it(self, cart):\n        cart.total()\n",
    "a mock for a whole class": CART + "\n\n@patch('shop.make')\nclass TestShop:\n    def test_it(self, cart):\n        cart.total()\n",
    "a method of a TestCase": CART + "\n\nclass TestShop(unittest.TestCase):\n    def test_it(self, cart):\n        cart.total()\n",
    "values for the whole file": "pytestmark = pytest.mark.parametrize('cart', [1])\n\n\n" + CART + TEST,
    "values for a whole class": (
        CART + "\n\nclass TestShop:\n    pytestmark = [pytest.mark.slow, pytest.mark.parametrize('cart', [1])]\n\n"
        "    def test_it(self, cart):\n        cart.total()\n"
    ),
    "a decorator of the project with the word in its name": (
        "def no_fixture(f): return f\n\n\n" + CART.replace("@pytest.fixture", "@no_fixture") + TEST
    ),
    "a fixture of another class": "class TestOne:\n    @pytest.fixture\n    def cart(self):\n        return Cart()\n" + TEST,
}


@pytest.mark.parametrize("code", NO_FIXTURE.values(), ids=NO_FIXTURE)
def test_any_other_parameter_stays_unknown(tmp_path, code):
    graph = build_python_graph(tmp_path, {"shop.py": SHOP, "tests/test_shop.py": TOP + code}, dead_code=False)
    assert _calls(graph) == {}


def test_a_helper_that_no_test_runner_calls_is_given_no_fixture(tmp_path):
    """Whoever calls it hands it what they like: each class that has the method is possible, and none is surer for the fixture of that name."""
    code = CART + TEST.replace("test_it", "helper")
    graph = build_python_graph(tmp_path, {"shop.py": SHOP, "tests/test_shop.py": TOP + code}, dead_code=False)
    assert _calls(graph, "helper") == {"Cart.total": MAY_RUN, "Big.total": MAY_RUN, "Line.total": MAY_RUN}


def test_a_file_is_not_parsed_for_a_decorator_that_it_does_not_set(tmp_path, monkeypatch):
    """``@property`` could be a fixture only in a file with ``property = pytest.fixture(...)``."""
    parsed = []
    read = py_fixtures._module
    monkeypatch.setattr(py_fixtures, "_module", lambda source: parsed.append(source) or read(source))
    size = "class Box:\n    @property\n    def size(self): ...\n\n    @staticmethod\n    def new(): ...\n"
    code = TOP + "shared = (\n    pytest.fixture\n)\n\n\n" + CART.replace("pytest.fixture", "shared") + TEST
    graph = build_python_graph(tmp_path, {"shop.py": SHOP, "box.py": size, "test_it.py": code})
    assert _calls(graph) == ONE
    assert size.encode() not in parsed and code.encode() in parsed


def test_no_file_of_another_language_is_read_for_a_fixture(tmp_path, monkeypatch):
    """An attribute of Rust is a decorator in the graph, and a file with ``#[inline]`` and ``inline = 1`` was parsed as Python."""
    pytest.importorskip("tree_sitter_rust")
    read: list[str] = []
    real = ast.parse
    monkeypatch.setattr(ast, "parse", lambda source, *more, **options: read.append(str(source)) or real(source, *more, **options))
    others = {
        "Cargo.toml": '[package]\nname = "shop"\nversion = "0.1.0"\nedition = "2021"\n',
        "src/lib.rs": "#[inline]\npub fn size() -> i32 {\n    let inline = 1;\n    inline\n}\n",
        "web/cart.ts": "const logged = make()\n\nexport class Cart {\n  @logged()\n  total(): number {\n    return 1\n  }\n}\n",
    }
    graph = build_graph(tmp_path, {"shop.py": SHOP, "test_shop.py": CART + TEST, **others})
    assert any(node.decorators for node in graph.iter_nodes() if node.file_path.endswith(".rs"))
    assert not [text for text in read if "pub fn" in text or "export class" in text]


def test_a_build_says_nothing_of_the_escapes_in_a_test(tmp_path, recwarn):
    """Python warns of each when it reads the text."""
    code = (
        CART
        + "\n\n@pytest.mark.parametrize('n', ['\\d'])\ndef test_it(cart, n='\\w'):\n    cart.total()\n\n\npytestmark = pytest.mark.slow\n"
    )
    assert _calls(build_python_graph(tmp_path, {"shop.py": SHOP, "tests/test_shop.py": TOP + code}, dead_code=False)) == ONE
    assert [str(each.message) for each in recwarn if issubclass(each.category, SyntaxWarning)] == []


def test_the_class_of_a_class_method_is_no_fixture(tmp_path):
    """Its call is as certain as in any other function."""
    code = "class Till:\n    @classmethod\n    def size(cls): ...\n\n    @classmethod\n    def test_all(cls):\n        size = cls.size\n        return size()\n"
    for path in ("till.py", "tests/test_till.py"):
        graph = build_python_graph(tmp_path / path[:4], {path: code}, dead_code=False)
        (edge,) = [e for e in graph.get_edges(edge_type=EdgeType.CALLS) if e.target_id.endswith("Till.size:Method")]
        assert edge.confidence == 0.8, path


INDIRECT = {
    "all": ('"cart", [2], indirect=True', ONE),
    "all, by its place": ('"cart", [2], True', ONE),
    "this one": ('"cart, n", [(2, 1)], indirect=["cart"]', ONE),
    "another one": ('"cart, n", [(Line(), 1)], indirect=["n"]', {}),
    "none": ('"cart", [Line()], indirect=False', {}),
    "an empty list": ('"cart", [Line()], indirect=[]', {}),
}


@pytest.mark.parametrize(("given", "links"), INDIRECT.values(), ids=INDIRECT)
def test_parametrize_hands_its_values_to_the_fixture_when_told_to(tmp_path, given, links):
    test = f"\n\n@pytest.mark.parametrize({given})\ndef test_it(cart, n=0):\n    cart.total()\n"
    assert _calls(build_python_graph(tmp_path, {"shop.py": SHOP, "tests/test_shop.py": TOP + CART + test}, dead_code=False)) == links


PLACES = {
    "a conftest beside it": ({"tests/unit/conftest.py": TOP + CART}, ONE),
    "a conftest above it": ({"tests/conftest.py": TOP + CART}, ONE),
    "the nearest of two": ({"tests/unit/conftest.py": TOP + CART, "conftest.py": TOP + LINE}, ONE),
    "none in the folder beside": ({"tests/other/conftest.py": TOP + CART}, {}),
    "one that asks for that of the same name above": (
        {"tests/unit/conftest.py": TOP + "@pytest.fixture\ndef cart(cart):\n    return cart.line()\n", "tests/conftest.py": TOP + CART},
        {"Line.total": 0.8},
    ),
    "one that the conftest imports": ({"tests/conftest.py": "from made import cart\n", "made.py": TOP + CART}, ONE),
}


@pytest.mark.parametrize(("files", "links"), PLACES.values(), ids=PLACES)
def test_where_pytest_looks_for_a_fixture(tmp_path, files, links):
    graph = build_python_graph(tmp_path, {"shop.py": SHOP, **files, "tests/unit/test_shop.py": TEST.lstrip()}, dead_code=False)
    assert _calls(graph) == links


def test_a_name_that_another_function_imports_is_no_fixture(tmp_path):
    """Nor does it make the one that pytest finds less certain."""
    code = CART + TEST + "\n\ndef test_other():\n    from made import cart\n    cart.line()\n"
    files = {"shop.py": SHOP, "made.py": "from shop import Line\n\ncart = Line()\n", "tests/conftest.py": TOP + CART}
    alone = {**files, "tests/test_shop.py": TEST.lstrip() + "\n\ndef test_other():\n    from made import cart\n    cart.line()\n"}
    for number, each in enumerate((alone, {**files, "tests/test_shop.py": TOP + code})):
        assert _calls(build_python_graph(tmp_path / str(number), each, dead_code=False)) == ONE


def _write(path: str, text: str) -> Callable[[Repo], None]:
    return lambda repo: repo.write(path, text)


def test_an_update_gives_the_links_a_full_build_does(tmp_path):
    """No step edits the test."""
    beside = {f"beside{n}.py": f"N = {n}\n" for n in range(9)}  # one changed file of a few would be built in full
    steps = [
        ("another object", _write("tests/conftest.py", TOP + LINE)),
        ("a nearer conftest", _write("tests/unit/conftest.py", TOP + CART)),
        ("that has another fixture now", _write("tests/unit/conftest.py", TOP + CART.replace("def cart", "def basket"))),
        ("and has it again", _write("tests/unit/conftest.py", TOP + CART)),
        ("beside one for each test", _write("tests/unit/conftest.py", TOP + CART + "\n\n@pytest.fixture(autouse=True)\ndef lamp(): ...\n")),
    ]
    files = {"shop.py": SHOP, "tests/conftest.py": TOP + CART, "tests/unit/test_shop.py": TEST.lstrip(), **beside}
    done = run_replay(tmp_path, steps, initial_files=files)
    line = {"Line.total": 0.8}
    assert [_calls(step.full) for step in done] == [line, ONE, line, ONE, ONE]
    near, far = "tests/unit/conftest.py:cart", "tests/conftest.py:cart"
    assert [_runs(step.full) for step in done[:4]] == [{("test_it", each)} for each in (far, near, far, near)]
    assert _runs(done[4].full) == {("test_it", near), ("conftest.py", "tests/unit/conftest.py:lamp")}
    assert [step.name for step in done if step.db_diff or not step.incremental_path_taken] == []


def _runs(graph: KnowledgeGraph) -> set[tuple[str, str]]:
    """(who, the fixture that pytest runs for it)."""
    return {
        (e.source_id.split(":")[1], e.target_id.rsplit(":", 1)[0])
        for e in graph.get_edges(edge_type=EdgeType.CALLS)
        if (e.metadata or {}).get("resolution_tier") == FIXTURE
    }


HERE = "tests/test_shop.py:"
USERS = {
    "a parameter": (CART + TEST, {("test_it", f"{HERE}cart")}),
    "a parameter with a written type": (CART + TEST.replace("cart)", "cart: Cart)", 1), {("test_it", f"{HERE}cart")}),
    "a fixture of a fixture": (
        CART + "\n\n@pytest.fixture\ndef line(cart):\n    return cart.line()\n\n\ndef test_it(line): ...\n",
        {("test_it", f"{HERE}line"), ("line", f"{HERE}cart")},
    ),
    "by a mark": (CART + '\n\n@pytest.mark.usefixtures("cart")\ndef test_it(): ...\n', {("test_it", f"{HERE}cart")}),
    "by a mark on the class": (
        CART + '\n\n@pytest.mark.usefixtures("cart")\nclass TestShop:\n    def test_it(self): ...\n',
        {("TestShop.test_it", f"{HERE}cart")},
    ),
    "by a mark for the whole file": (
        "pytestmark = pytest.mark.usefixtures('cart')\n\n\n" + CART + "\n\ndef test_it(): ...\n",
        {("test_it", f"{HERE}cart")},
    ),
    "by a mark in a TestCase, which takes none by a parameter": (
        CART + "\n\n@pytest.mark.usefixtures('cart')\nclass TestShop(unittest.TestCase):\n    def test_it(self): ...\n",
        {("TestShop.test_it", f"{HERE}cart")},
    ),
    "a mock": (CART + "\n\n@patch('shop.make')\ndef test_it(cart): ...\n", set()),
    "one for each test, which says nothing of a single one": (
        CART.replace("fixture", "fixture(autouse=True)") + "\n\ndef test_it(): ...\n\n\ndef test_other(cart): ...\n",
        {("test_shop.py", f"{HERE}cart"), ("test_other", f"{HERE}cart")},
    ),
    "one for each test of a class": (
        "class TestShop:\n    @pytest.fixture(autouse=True)\n    def cart(self): ...\n\n    def test_in(self): ...\n\n\ndef test_it(): ...\n",
        {("TestShop", f"{HERE}TestShop.cart")},
    ),
    "one that is not for each test": (CART.replace("fixture", "fixture(autouse=False)") + "\n\ndef test_it(): ...\n", set()),
    "a value of parametrize": (CART + TEST.replace("def test_it", '@pytest.mark.parametrize("cart", [1])\ndef test_it'), set()),
    "a default": (CART + TEST.replace("(cart)", "(cart=None)"), set()),
    "a helper": (CART + TEST.replace("test_it", "helper"), set()),
}


@pytest.mark.parametrize(("code", "users"), USERS.values(), ids=USERS)
def test_who_uses_a_fixture(tmp_path, code, users):
    graph = build_python_graph(tmp_path, {"shop.py": SHOP, "tests/test_shop.py": TOP + code}, dead_code=False)
    assert _runs(graph) == users
    assert all(
        e.confidence == 1.0 for e in graph.get_edges(edge_type=EdgeType.CALLS) if (e.metadata or {}).get("resolution_tier") == FIXTURE
    )


GIVEN = """import pytest


@pytest.fixture{autouse}
def cart(request):
    print("RAN", request.node.originalname)
    return 42


@pytest.mark.parametrize("cart", [12])
def test_direct(cart): ...


@pytest.mark.parametrize("cart", [12], indirect=True)
def test_indirect(cart): ...


def test_by_name(cart): ...


def test_without(): ...


@pytest.mark.usefixtures("cart")
@pytest.mark.parametrize("cart", [12])
def test_both(cart): ...


@pytest.mark.parametrize("cart", [12])
def test_asks(request, cart): request.getfixturevalue("cart")


@pytest.mark.parametrize("cart", [12])
class TestAll:
    def test_in(self, cart): ...
"""


@pytest.mark.parametrize("autouse", ["", "(autouse=True)"])
def test_a_value_from_parametrize_stands_in_place_of_the_fixture(tmp_path, autouse):
    """However the test asks for it: held against pytest itself. One that runs for each test has a link from the file for all of these."""
    graph = build_python_graph(tmp_path, {"test_shop.py": GIVEN.format(autouse=autouse)}, dead_code=False)
    command = [sys.executable, "-P", "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider", "test_shop.py"]
    said = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True).stdout
    ran = {name for line in said.splitlines() if "RAN" in line for name in [line.split("RAN ")[1].split()[0].rstrip(".")]}
    assert "test_by_name" in ran and "passed" in said
    linked = {user.removesuffix(".py").rpartition(".")[2] for user, _ in _runs(graph)}
    assert linked == (ran if not autouse else ran - {"test_without"} | {"test_shop"})


LAMP = "\n\n@pytest.fixture\ndef lamp(): ...\n"
CART_, LAMP_ = ("cart", 1.0), ("lamp", 1.0)
ASKED = {
    "written there": ("def test_it(request):\n    request.getfixturevalue('cart').total()\n", {CART_}),
    "by the name of the argument": ("def test_it(request):\n    request.getfixturevalue(argname='cart')\n", {CART_}),
    "in a function inside": ("def test_it(request):\n    def late(): return request.getfixturevalue('cart')\n    late()\n", {CART_}),
    "in a fixture": ("@pytest.fixture\ndef test_it(request): return request.getfixturevalue('cart')\n", {CART_}),
    "one of two": ("def test_it(request, big):\n    request.getfixturevalue('cart' if big else 'lamp')\n", {("cart", 0.6), ("lamp", 0.6)}),
    "a variable": (
        "def test_it(request, big):\n    if big:\n        name = 'cart'\n    else:\n        name = 'lamp'\n    request.getfixturevalue(name)\n",
        {("cart", 0.6), ("lamp", 0.6)},
    ),
    "a variable of the file": ("NAME = 'cart'\n\n\ndef test_it(request):\n    request.getfixturevalue(NAME)\n", {CART_}),
    "a loop": (
        "def test_it(request):\n    for name in ('cart', 'lamp'):\n        request.getfixturevalue(name)\n",
        {("cart", 0.6), ("lamp", 0.6)},
    ),
    "parametrize": (
        "@pytest.mark.parametrize('name', ['cart', 'lamp'])\ndef test_it(request, name):\n    request.getfixturevalue(name)\n",
        {CART_, LAMP_},
    ),
    "parametrize with more": (
        "@pytest.mark.parametrize('n, name', [(1, 'cart'), pytest.param(2, 'lamp', id='x')])\ndef test_it(request, n, name):\n    request.getfixturevalue(name)\n",
        {CART_, LAMP_},
    ),
    "also by a parameter: always": (
        "def test_it(request, cart, big):\n    request.getfixturevalue('cart' if big else 'lamp')\n",
        {CART_, ("lamp", 0.6)},
    ),
    "a name that no fixture has": ("def test_it(request):\n    request.getfixturevalue('nothing')\n", set()),
    "a name made while it runs": ("def test_it(request):\n    request.getfixturevalue('ca' + 'rt')\n", set()),
    "something else that has such a method": ("def test_it():\n    request = Cart()\n    request.getfixturevalue('cart')\n", set()),
}


@pytest.mark.parametrize(("code", "used"), ASKED.values(), ids=ASKED)
def test_a_fixture_that_a_test_asks_for_while_it_runs(tmp_path, code, used):
    graph = build_python_graph(tmp_path, {"shop.py": SHOP, "tests/test_shop.py": f"{TOP}{CART}{LAMP}\n\n{code}"}, dead_code=False)
    found = [e for e in graph.get_edges(edge_type=EdgeType.CALLS) if (e.metadata or {}).get("resolution_tier") == FIXTURE]
    assert {(e.target_id.split(":")[1], e.confidence) for e in found if ":test_it:" in e.source_id} == used


def test_the_fixture_of_a_star_import_when_another_test_imports_the_name_itself(tmp_path):
    """pytest gives ``test_it`` the one of fixes.py, though a conftest has one, too."""
    code = "from fixes import *\n\n\ndef test_other():\n    from shop import cart\n    cart()\n\n\ndef test_it(cart): ...\n"
    files = {"shop.py": SHOP + "\n\ndef cart(): ...\n", "fixes.py": TOP + CART, "tests/conftest.py": TOP + CART, "tests/test_shop.py": code}
    assert _runs(build_python_graph(tmp_path, files, dead_code=False)) == {("test_it", "fixes.py:cart")}


def test_an_update_when_the_fixture_that_a_test_asks_for_comes(tmp_path):
    files = {"shop.py": SHOP, "tests/test_shop.py": TOP + "def test_it(request):\n    request.getfixturevalue('cart')\n"}
    steps = [
        ("it comes", lambda repo: repo.write("tests/conftest.py", TOP + CART)),
        ("it goes", lambda repo: (repo.path / "tests/conftest.py").unlink()),
    ]
    done = run_replay(tmp_path, steps, initial_files=files)
    assert [_runs(step.incremental) for step in done] == [{("test_it", "tests/conftest.py:cart")}, set()]
    assert [step.name for step in done if step.db_diff] == []
