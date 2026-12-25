"""Every link of a call has the place of that call, so two calls of one name on one line are never taken for each other."""

from __future__ import annotations

from pathlib import Path

import pytest

from code_intel.review.engine import review
from code_intel.tests.differential import Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph

KINDS = """\
class Goods:
    def price(self, x) -> "Goods":
        return self


class Shipping:
    def price(self, x, y):
        return x + y


class Cheap(Goods):
    def price(self, x):
        return self


def tax(x):
    return x
"""
HEAD = "from shop.kinds import Goods, Shipping, tax\n\n\n"


def _places(tmp_path: Path, body: str) -> list[tuple[str, str]]:
    """(name of the target, the source text from the link's place on) for each link of a call or use in ``f``."""
    text = HEAD + body
    graph = build_python_graph(tmp_path, {"shop/kinds.py": KINDS, "shop/use.py": text}, dead_code=False)
    lines, found = text.split("\n"), []
    for edge in graph.iter_edges():
        if edge.type in ("CALLS", "REFERENCES") and edge.source_id.startswith("shop/use.py:f:"):
            line, column = (edge.metadata or {}).get("call_at") or (0, 0)
            found.append((edge.target_id.split(":")[1], lines[line - 1][column:] if line else "no place"))
    return sorted(found)


@pytest.mark.parametrize(
    ("body", "places"),
    [
        (
            "def f(goods: Goods, shipping: Shipping):\n    return goods.price(2) + shipping.price(2, 3)\n",
            [
                ("Cheap.price", "price(2) + shipping.price(2, 3)"),  # an override that may run there
                ("Goods.price", "price(2) + shipping.price(2, 3)"),
                ("Shipping.price", "price(2, 3)"),
            ],
        ),
        ("def f():\n    return tax(1) + tax(2)\n", [("tax", "tax(1) + tax(2)"), ("tax", "tax(2)")]),
        (
            "def f(goods: Goods):\n    return goods.price(1) or goods.price(2)\n",
            [(who, at) for who in ("Cheap.price", "Goods.price") for at in ("price(1) or goods.price(2)", "price(2)")],
        ),
        ("def f():\n    return 'déjà 🛒', tax(1)\n", [("tax", "tax(1)")]),  # characters, not bytes
        (
            "def f(goods: Goods):\n    return (\n        goods\n        .price(1)\n    )\n",  # the call begins a line before its name
            [("Cheap.price", "price(1)"), ("Goods.price", "price(1)")],
        ),
        ("def f(run):\n    return run(tax)\n", [("tax", "tax)")]),  # handed on, not called
        ("def f():\n    levy = tax\n    return levy(1)\n", [("tax", "levy(1)"), ("tax", "tax")]),  # the name that is written there
    ],
)
def test_a_link_stands_where_the_name_of_its_call_begins(tmp_path, body, places):
    assert _places(tmp_path, body) == places


def test_a_call_of_its_own_object_that_only_a_subclass_answers_has_its_place(tmp_path):
    text = (
        "class Base:\n    def f(self):\n        return self.g(1) + self.g(2)\n\n\nclass Sub(Base):\n    def g(self, x):\n        return x\n"
    )
    graph = build_python_graph(tmp_path, {"shop/base.py": text}, dead_code=False)
    links = [e for e in graph.iter_edges() if e.type == "CALLS" and e.target_id.endswith("Sub.g:Method")]
    assert sorted((e.metadata or {})["call_at"] for e in links) == [[3, 20], [3, 32]]


USE = HEAD + "def total(goods: Goods, shipping: Shipping):\n    return goods.price(2) + shipping.price(2, 3)\n"


def test_calls_that_wait_for_a_class_that_comes_later_have_their_places(tmp_path):
    """One on a value that is surely of its own class for now, one of its own object that nothing answers yet: ``app.py`` does not
    change, and the graph keeps both for the build that brings the class."""
    kinds = "class Goods:\n    def fresh(self): return Goods()\n    def price(self, x): return x\n\n\nclass Base:\n    pass\n"
    line = "        return goods.fresh().price(1) + goods.fresh().price(2), self.shown(1) + self.shown(2)"
    app = f"from shop.kinds import Base, Goods\n\n\nclass Page(Base):\n    def rows(self, goods: Goods):\n{line}\n"
    later = """\
from shop.app import Page
from shop.kinds import Goods


class Cheap(Goods):
    def fresh(self): return Cheap()
    def price(self, x): return -x


class Shown(Page):
    def shown(self, x): return x
"""

    def places(graph) -> dict[str, list[int]]:
        links = [e for e in graph.iter_edges() if e.type == "CALLS" and e.source_id == "shop/app.py:Page.rows:Method"]
        found = [(e.target_id.split(":")[1], (e.metadata or {})["call_at"]) for e in links]
        assert {at[0] for _, at in found} == {6}
        return {name: sorted(at[1] for to, at in found if to == name) for name, _ in found if not name.endswith("fresh")}

    price, shown = [line.index("price"), line.rindex("price")], [line.index("shown"), line.rindex("shown")]
    built = build_python_graph(tmp_path / "one", {"shop/kinds.py": kinds, "shop/app.py": app, "shop/later.py": later}, dead_code=False)
    assert places(built) == {"Goods.price": price, "Cheap.price": price, "Shown.shown": shown}

    def first(repo: Repo) -> None:
        repo.write("shop/kinds.py", kinds)
        repo.write("shop/app.py", app)

    steps = [
        ("none", first),
        ("later", lambda repo: repo.write("shop/later.py", later)),
        ("gone", lambda repo: (repo.path / "shop/later.py").unlink()),
    ]
    waiting = {"Cheap.price": price[:1], "Shown.shown": shown[:1]}  # what is stored is one link for each caller and target
    for step, more in zip(run_replay(tmp_path, steps), ({}, waiting, {}), strict=True):
        assert (step.db_diff, places(step.incremental)) == ("", {"Goods.price": price[:1], **more}), step.name


@pytest.fixture
def shop(git_repo):
    repo = git_repo("shop")
    repo.write("pyproject.toml", '[project]\nname = "shop"\nversion = "0.1"\n')
    repo.write("shop/__init__.py", "")
    repo.write("shop/kinds.py", KINDS)
    repo.write("shop/use.py", USE)
    repo.commit("shop")
    return repo


def _broken(shop, old: str, new: str, path: str = "shop/kinds.py") -> list[tuple[str, int, int]]:
    text = (shop.path / path).read_text()
    assert old in text
    shop.write(path, text.replace(old, new, 1))
    shop.commit("change")
    found = [f for f in review(shop.path, "HEAD~1..HEAD").findings if f.rule == "broken-call"]
    return [((f.symbol or "").split(":")[1], f.facts["broken_sites"], f.evidence[0].line or 0) for f in found]


def test_the_other_call_of_that_name_on_the_line_is_not_held_against_a_method_that_changed(shop):
    assert _broken(shop, "def price(self, x, y):", "def price(self, x, y, z=0):") == []  # goods.price(2) is none of its calls


def test_the_call_that_breaks_is_told_and_only_that_one(shop):
    assert _broken(shop, "def price(self, x, y):", "def price(self, x, y, z):") == [("Shipping.price", 1, 5)]


def test_both_calls_of_one_method_on_one_line_are_told(shop):
    shop.write("shop/use.py", HEAD + "def total():\n    return tax(1) + tax(2)\n")
    shop.commit("two of one")
    assert _broken(shop, "def tax(x):", "def tax(x, rate):") == [("tax", 2, 5)]


def _broken_at(shop, change) -> set[tuple[str, int]]:
    """The places of the calls that break when *change* is made to each file."""
    for path in sorted(p.relative_to(shop.path).as_posix() for p in (shop.path / "shop").glob("*.py")):
        shop.write(path, change(path, (shop.path / path).read_text()))
    shop.commit("change")
    found = [f for f in review(shop.path, "HEAD~1..HEAD").findings if f.rule == "broken-call"]
    places = [(e.path, e.line or 0) for f in found for e in f.evidence if e.path.startswith("shop/case")]
    assert len(places) == sum(f.facts["broken_sites"] for f in found) == len(set(places))
    return set(places)


def test_a_call_by_another_name_is_judged_by_itself(shop):
    bodies = [
        "    levy = tax\n    return tax(1) + levy(2, 3)\n",  # breaks, in line 6
        "    levy = tax\n    return tax(1, 2) + levy(3, 4)\n",
        # what a variable holds at a call is not certain: here two things, and here another one first
        "    levy = max\n    if goods:\n        levy = tax\n    return levy(3)\n",
        "    levy = abs\n    first = levy(2)\n    levy = tax\n    return first + levy(4, 1)\n",
    ]
    shop.write("shop/kinds.py", KINDS.replace("def tax(x):", "def tax(x, rate=0):"))
    for n, body in enumerate(bodies):
        shop.write(f"shop/case{n}.py", HEAD + "def total(goods=None):\n" + body)
    shop.commit("by another name")
    assert _broken_at(shop, lambda _path, text: text.replace("def tax(x, rate=0):", "def tax(x, rate):")) == {("shop/case0.py", 6)}


def test_a_function_that_is_imported_under_another_name_is_found_by_it(shop):
    shop.write("shop/use.py", "from shop.kinds import tax as levy\n\n\ndef total():\n    return levy(1) + levy(2, 3)\n")
    shop.commit("by another name")
    assert _broken(shop, "def tax(x):", "def tax(x, rate):") == [("tax", 1, 5)]


LONG = """\
def total(goods: Goods, shipping: Shipping):
    return shipping.price(
        2,
        3,
    )
"""


def test_a_call_is_judged_when_the_change_touches_any_line_of_it(shop):
    inner = LONG.replace("2,", "max(\n            1,\n            2,\n        ),")
    in_brackets = LONG.replace("shipping.price(", "(shipping\n    .price(").replace("    )\n", "    ))\n")
    cases = [  # before, what goes, what comes, whether the call breaks by it
        (LONG, "        3,\n", "", True),  # taken out: no line is new
        (LONG, "        3,\n", "        z=3,\n", True),
        (LONG, "        3,\n", "        4,\n", False),
        (in_brackets, "2,\n        3,", "2,", True),
        # what it is handed changes inside, and the call itself was wrong before
        (inner.replace("        3,\n", ""), "            1,\n", "            5,\n", False),
        (inner, "            1,\n", "", False),
    ]
    at = {f"shop/case{n}.py": case for n, case in enumerate(cases)}
    for path, (before, old, _, _) in at.items():
        assert old in before
        shop.write(path, HEAD + before)
    shop.commit("over several lines")

    def change(path: str, text: str) -> str:
        return text.replace(at[path][1], at[path][2], 1) if path in at else text

    assert _broken_at(shop, change) == {(path, 5) for path, (*_, breaks) in at.items() if breaks}


def test_a_changed_line_is_judged_call_by_call(shop):
    assert _broken(shop, "goods.price(2) + shipping.price(2, 3)", "goods.price(2) + shipping.price(3)", "shop/use.py") == [
        ("Shipping.price", 1, 5)
    ]
