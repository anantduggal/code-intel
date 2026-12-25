"""`code-intel sites`: the graph's edges joined with a word search, every hit classified, nothing dropped."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.db import GraphStore
from code_intel.skills import source
from code_intel.skills.report import render
from code_intel.skills.sites import OPEN_CLASSES, Hit, Sites, find_sites
from code_intel.skills.source import LineView, Match, PythonView, Shape, pieces, receiver, search, use_shape, view_of
from code_intel.tests.graph_fixture import build_graph, build_python_graph

FILES = {
    "shop/__init__.py": "",
    "shop/cart.py": '''"""Carts. A total is the sum of the prices."""


class Cart:
    def __init__(self):
        self.items = []

    def total(self):
        return sum(self.items)


class Order:
    def total(self):
        return 0


def checkout(cart: Cart, order: Order):
    # the total decides the charge
    a = cart.total()
    b = order.total()
    return a + b


def report(cart: Cart):
    def line():
        return cart.total()
    return line()


def registry(fn):
    return fn
''',
    "shop/api.py": """from shop.cart import checkout as co
from shop.cart import Cart, Order, registry


@registry
def handle():
    return co(Cart(), Order())


def dynamic(obj):
    return getattr(obj, "total")()
""",
    "tests/test_cart.py": """from shop.cart import Cart


def test_total():
    assert Cart().total() == 0
""",
    "README.md": "Call checkout() to pay the total.\n",
}
CART_TOTAL = "shop/cart.py:Cart.total:Method"


def built(root: Path, files: dict[str, str]) -> Path:
    """Write ``files`` under ``root``, build their graph, and return the graph's path."""
    graph = build_python_graph(root, files)
    db = root.parent / "graph.db"
    adapter = GraphStore(db)
    adapter.init_db()
    adapter.bulk_load(graph)
    del adapter
    return db


@pytest.fixture(scope="module")
def shop(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    root = tmp_path_factory.mktemp("sites") / "repo"
    return root, built(root, FILES)


@pytest.fixture(scope="module")
def adapter(shop: tuple[Path, Path]) -> GraphStore:
    a = GraphStore(shop[1])
    a.init_db(read_only=True)
    return a


@pytest.fixture(scope="module")
def cart_total(shop: tuple[Path, Path], adapter: GraphStore) -> Sites:
    return find_sites(adapter, CART_TOTAL, shop[0])


def test_the_links_into_a_name_are_found_by_the_symbols_that_have_it(
    shop: tuple[Path, Path], adapter: GraphStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Without that SQLite walks through every link of the project for each question."""
    asked, query = list[tuple[str, Any]](), GraphStore.query

    def noted(self: GraphStore, sql: str, parameters: Any = None) -> list[tuple[Any, ...]]:
        asked.append((sql, parameters))
        return query(self, sql, parameters)

    monkeypatch.setattr(GraphStore, "query", noted)
    find_sites(adapter, CART_TOTAL, shop[0])
    of_links = [query(adapter, f"EXPLAIN QUERY PLAN {sql}", given) for sql, given in asked if " Link " in sql]
    by_index = ("SEARCH r USING INDEX links_into (target=?", "SEARCH r USING PRIMARY KEY (source=?")  # into some symbols, or out of them
    assert of_links and all(any(step.startswith(by_index) for *_, step in plan) for plan in of_links)


def class_at(sites: Sites, path: str, line: int) -> str:
    return next(h.cls for h in sites.hits if (h.path, h.line) == (path, line))


@pytest.mark.parametrize(
    ("path", "line", "cls"),
    [
        ("shop/cart.py", 19, "calls-target"),  # cart.total(): the graph resolves it to Cart.total
        ("shop/cart.py", 20, "calls-other"),  # order.total(): Order.total, a different symbol of the same name
        ("shop/cart.py", 8, "definition"),
        ("shop/cart.py", 13, "definition"),
        ("shop/cart.py", 1, "text"),  # the module docstring
        ("shop/cart.py", 18, "text"),  # a comment
        ("shop/api.py", 11, "name-string"),  # getattr(obj, "total"): a possible dynamic call
        ("README.md", 1, "unindexed"),  # a file the graph does not parse
    ],
)
def test_each_hit_gets_the_class_its_line_calls_for(cart_total: Sites, path: str, line: int, cls: str) -> None:
    assert class_at(cart_total, path, line) == cls


def test_every_whole_word_occurrence_lands_in_exactly_one_class(cart_total: Sites) -> None:
    assert len(cart_total.hits) == sum(len(re.findall(r"\btotal\b", text)) for text in FILES.values())


def test_a_call_inside_a_nested_def_is_credited_to_the_nested_def(cart_total: Sites) -> None:
    hit = next(h for h in cart_total.hits if (h.path, h.line) == ("shop/cart.py", 26))
    assert (hit.cls, hit.enclosing) == ("calls-target", "report.line")
    assert "shop/cart.py:report.line" in cart_total.callers()
    assert "shop/cart.py:report" not in cart_total.callers()


def test_an_open_line_makes_the_caller_list_a_lower_bound(cart_total: Sites) -> None:
    assert cart_total.open_items(include_tests=True) >= 1
    assert "lower bound" in render(cart_total, include_tests=True)


def test_hits_in_tests_are_counted_but_listed_only_on_request(cart_total: Sites) -> None:
    assert "in tests: --tests lists them" in render(cart_total)
    assert "tests/test_cart.py" in render(cart_total, include_tests=True)


def test_an_import_alias_is_searched_and_its_calls_are_callers(shop: tuple[Path, Path], adapter: GraphStore) -> None:
    sites = find_sites(adapter, "shop/cart.py:checkout:Function", shop[0])
    assert "co" in sites.names
    assert class_at(sites, "shop/api.py", 7) == "calls-target"  # co(Cart(), Order())
    assert sites.callers() == ["shop/api.py:handle"]


def test_with_no_open_line_the_answer_says_it_is_complete(shop: tuple[Path, Path], adapter: GraphStore) -> None:
    sites = find_sites(adapter, "shop/cart.py:checkout:Function", shop[0])
    assert not sites.graph_only  # the module-level import edge is covered by the import line
    assert "complete for these names" in render(sites)


def test_a_decorator_use_is_a_caller(shop: tuple[Path, Path], adapter: GraphStore) -> None:
    sites = find_sites(adapter, "shop/cart.py:registry:Function", shop[0])
    assert class_at(sites, "shop/api.py", 5) == "decorator"
    assert sites.callers() == ["shop/api.py:handle"]


def test_cli_text_report_names_the_other_callee(shop: tuple[Path, Path]) -> None:
    root, db = shop
    run = CliRunner().invoke(cli, ["sites", "Cart.total", "--db", str(db), "--repo", str(root)])
    assert run.exit_code == 0, run.output
    assert "CALLS THE TARGET" in run.output and "-> Order.total" in run.output


def test_cli_json_carries_callers_and_counts(shop: tuple[Path, Path]) -> None:
    root, db = shop
    run = CliRunner().invoke(cli, ["sites", "checkout", "--db", str(db), "--repo", str(root), "--json"])
    data = json.loads(run.output)
    assert data["callers"] == ["shop/api.py:handle"] and data["counts"]["calls-target"] == 1


def test_cli_path_line_means_the_def_holding_that_line(shop: tuple[Path, Path]) -> None:
    root, db = shop  # the skills tell agents to pass a call line on, to get its caller's own sites
    run = CliRunner().invoke(cli, ["sites", "shop/cart.py:19", "--db", str(db), "--repo", str(root)])
    assert run.exit_code == 0, run.output
    assert run.output.startswith("sites of ") and "checkout" in run.output.splitlines()[0]


def test_cli_name_mode_searches_a_word_with_no_graph_symbol(shop: tuple[Path, Path]) -> None:
    root, db = shop
    run = CliRunner().invoke(cli, ["sites", "--name", "items", "--db", str(db), "--repo", str(root)])
    assert run.exit_code == 0 and "Name mode" in run.output and "shop/cart.py:6" in run.output


def test_name_mode_prints_the_line_where_a_symbol_is_handed_on(tmp_path: Path) -> None:
    """The graph knows whose name stands there, but asked for the word alone, each line that has it is wanted."""
    db = built(tmp_path / "repo", {"a.py": "def price(n):\n    return n\n\n\nbest = max([1], key=price)\n"})
    run = CliRunner().invoke(cli, ["sites", "--name", "price", "--db", str(db), "--repo", str(tmp_path / "repo")])
    assert run.exit_code == 0 and "a.py:5  at module level  best = max([1], key=price)" in run.output
    assert ": 0 code line(s) to decide by reading" in run.output  # the graph has decided it


def test_name_mode_prints_every_line_that_calls_or_decorates(tmp_path: Path) -> None:
    files = {
        "a.py": "def price(n):\n    return n\n\n\n@price\ndef rate():\n    return price(3)\n",
        "b.py": "def price(n):\n    return n + 1\n\n\nbest = price(4)\nworst = price(5)\n",
        "test_b.py": "from b import price\n\n\ndef test_price():\n    assert price(1) == 2\n",
        "notes.md": "price\n" * 9,
    }
    db = built(tmp_path / "repo", files)

    def told(*more: str) -> list[str]:
        run = CliRunner().invoke(cli, ["sites", "--name", "price", "--db", str(db), "--repo", str(tmp_path / "repo"), *more])
        assert run.exit_code == 0, run.output
        return [line.strip() for line in run.output.splitlines()]

    lines = told()
    at = lines.index("CALLS THE GRAPH RESOLVES, by callee (4)")
    callees = {lines[at + 1]: lines[at + 2 : at + 4], lines[at + 4]: lines[at + 5 : at + 7]}
    assert callees == {
        "-> price (a.py): 2 lines": ["a.py:5  in rate  @price", "a.py:7  in rate  return price(3)"],
        "-> price (b.py): 2 lines": ["b.py:5  at module level  best = price(4)", "b.py:6  at module level  worst = price(5)"],
    }
    # what is not printed is said, and how to see it: nine lines of a page are a sample of eight, and the tests are not asked for
    assert lines[-1].endswith("1 hit(s) are not listed above: --limit 41 lists them; 2 in tests: --tests lists them.")
    whole = told("--tests", "--limit", "41")
    assert whole[-1].endswith("every hit is listed above.") and "test_b.py:5  in test_price [test]  assert price(1) == 2" in whole
    assert sum(line.startswith("notes.md:") for line in whole) == 9


def test_name_mode_says_how_many_lines_a_limit_leaves_out(tmp_path: Path) -> None:
    db = built(tmp_path / "repo", {"a.py": "def price(n):\n    return n\n\n\none = price(1)\ntwo = price(2)\nthree = price(3)\n"})
    run = CliRunner().invoke(cli, ["sites", "--name", "price", "--limit", "1", "--db", str(db), "--repo", str(tmp_path / "repo")])
    assert "-> price (a.py): 3 lines" in run.output and "a.py:5" in run.output and "a.py:6" not in run.output
    assert "… 2 more (--limit)" in run.output and "2 hit(s) are not listed above: --limit 3 lists them." in run.output
    assert "every hit is listed above" not in run.output


# ------------------------------------------------------------------------------------------------ closed only when settled
# A use is closed only when the graph or the text settles it; each spec below is a way a use could be closed wrongly.

EDGE_FILES = {
    "lib/__init__.py": "",
    "lib/core.py": """class A:
    def fail(self):
        return 1


class B:
    def fail(self):
        return 2


class C:
    def fail(self): return self.inner.fail()


class Registry:
    def register(self, fn):
        return fn


def helper(x):
    return x


DEFAULT = helper(3)


def mixed(a: A, b):
    a.fail()
    return b.fail()


def twice(a: A):
    a.fail()
    return a.fail()


def install(registry):
    @registry.register
    def plugin():
        return 0
    return plugin
""",
    "lib/use.py": """from lib.core import (
    helper as h,
)


def via_alias():
    return h(1)


def commented():
    # helper, called through its alias
    return h(2)
""",
    "lib/local.py": """from lib.core import helper


def configure(helper=None, *, retries=1):
    if helper:
        return dict(helper=helper, retries=retries)
    return helper
""",
}
FRESH = "lib/fresh.py", "from lib.core import helper\n\n\ndef late():\n    return helper(4)\n"


@pytest.fixture(scope="module")
def edge_repo(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, GraphStore]:
    root = tmp_path_factory.mktemp("edges") / "repo"
    db = built(root, EDGE_FILES)
    (root / FRESH[0]).write_text(FRESH[1])  # written after the build: the graph does not have it
    a = GraphStore(db)
    a.init_db(read_only=True)
    return root, a


def sites_of(edge_repo: tuple[Path, GraphStore], node_id: str, *, follow_import_aliases: bool = True) -> Sites:
    root, adapter = edge_repo
    return find_sites(adapter, node_id, root, follow_import_aliases=follow_import_aliases)


def hit_at(sites: Sites, path: str, needle: str) -> Hit:
    """The hit on the line of ``path`` that holds ``needle`` (the needle names the line, the spec stays readable)."""
    source = {**EDGE_FILES, FRESH[0]: FRESH[1]}[path]
    line = next(i for i, text in enumerate(source.split("\n"), 1) if needle in text)
    return next(h for h in sites.hits if (h.path, h.line) == (path, line))


def test_a_decorator_the_graph_cannot_resolve_is_open(edge_repo: tuple[Path, GraphStore]) -> None:
    sites = sites_of(edge_repo, "lib/core.py:Registry.register:Method")
    assert hit_at(sites, "lib/core.py", "@registry.register").cls == "unresolved-call"
    assert sites.open_items() >= 1


def test_a_same_name_call_on_another_receiver_stays_open(edge_repo: tuple[Path, GraphStore]) -> None:
    hit = hit_at(sites_of(edge_repo, "lib/core.py:B.fail:Method"), "lib/core.py", "return b.fail()")
    assert hit.cls == "unresolved-call" and "A.fail" in hit.note


def test_a_second_call_on_the_same_receiver_is_credited_like_the_first(edge_repo: tuple[Path, GraphStore]) -> None:
    assert hit_at(sites_of(edge_repo, "lib/core.py:A.fail:Method"), "lib/core.py", "    return a.fail()").cls == "calls-target"


def test_a_code_file_the_graph_lacks_is_open_not_unindexed(edge_repo: tuple[Path, GraphStore]) -> None:
    sites = sites_of(edge_repo, "lib/core.py:helper:Function")
    assert hit_at(sites, FRESH[0], "return helper(4)").cls == "unresolved-call"
    assert any(FRESH[0] in note and "not in the graph" in note for note in sites.notes)


def test_a_module_level_call_is_listed_as_a_module_caller(edge_repo: tuple[Path, GraphStore]) -> None:
    assert "lib/core.py:<module>" in sites_of(edge_repo, "lib/core.py:helper:Function").callers()


def test_on_a_one_line_def_only_the_defined_name_is_the_definition(edge_repo: tuple[Path, GraphStore]) -> None:
    sites = sites_of(edge_repo, "lib/core.py:C.fail:Method")
    line = hit_at(sites, "lib/core.py", "return self.inner.fail()").line
    classes = sorted(h.cls for h in sites.hits if (h.path, h.line) == ("lib/core.py", line))
    assert len(classes) == 2 and classes.count("definition") == 1


def test_a_multi_line_import_is_an_import_and_its_alias_is_followed(edge_repo: tuple[Path, GraphStore]) -> None:
    sites = sites_of(edge_repo, "lib/core.py:helper:Function")
    assert "h" in sites.names
    assert hit_at(sites, "lib/use.py", "helper as h,").cls == "import"


def test_an_edge_from_a_def_whose_only_mention_is_prose_is_graph_only(edge_repo: tuple[Path, GraphStore]) -> None:
    sites = sites_of(edge_repo, "lib/core.py:helper:Function", follow_import_aliases=False)
    assert "lib/use.py:commented:Function" in [g.caller for g in sites.graph_only]


def test_a_parameter_its_keyword_label_and_its_uses_are_local_not_open(edge_repo: tuple[Path, GraphStore]) -> None:
    sites = sites_of(edge_repo, "lib/core.py:helper:Function")
    for needle in ("def configure(helper=None", "if helper:", "dict(helper=helper", "return helper"):
        assert hit_at(sites, "lib/local.py", needle).cls == "local", needle
    assert not [h for h in sites.hits if h.path == "lib/local.py" and h.cls in OPEN_CLASSES]


def test_in_name_mode_a_parameter_of_that_name_is_wanted_not_local(edge_repo: tuple[Path, GraphStore]) -> None:
    sites = sites_of(edge_repo, "name:helper")
    assert hit_at(sites, "lib/local.py", "if helper:").cls == "reference"


@pytest.mark.parametrize(
    ("path", "define", "blanks", "cls"),
    [
        ("bundle.js", "function c(n){return n}", "", "unresolved-call"),  # a build leaves minified files out of the graph
        ("bundle.js", "function c(n){return n}", "  ", "unresolved-call"),
        ("table.py", "def c(n): return n", "", "calls-target"),
    ],
)
def test_a_line_of_a_whole_bundle_is_answered(tmp_path: Path, path: str, define: str, blanks: str, cls: str) -> None:
    """One statement of 200,000 characters that JavaScript and Python both read, as a bundler or a data table writes it."""
    line = "x=[" + ",".join(["a" + "[0].b(1)" * 249 + ",c(1)"] * 100) + "]"
    adapter = GraphStore(tmp_path / "graph.db")
    adapter.init_db()
    adapter.bulk_load(build_graph(tmp_path, {path: f"{define}\n{blanks}{line}\n"}))
    sites = find_sites(adapter, "name:c", tmp_path / "repo")
    assert [(h.line, h.code) for h in sites.hits] == [(1, define), (2, line[:160])]
    if path.endswith(".py"):
        sites = find_sites(adapter, "table.py:c:Function", tmp_path / "repo")
    assert [h.cls for h in sites.hits] == ["definition", cls]


# ------------------------------------------------------------------------------------------------ source.py


def test_search_outside_git_walks_the_tree_and_skips_dependencies_and_binaries(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("def total():\n    return total\n")
    (tmp_path / "node_modules").mkdir()
    (tmp_path / "node_modules" / "b.js").write_text("total()\n")
    (tmp_path / "bin.dat").write_bytes(b"\0total")
    assert [(m.path, m.line) for m in search(tmp_path, ["total"])] == [("a.py", 1), ("a.py", 2)]


def match(text: str, name: str = "total") -> Match:
    return Match("x", 1, text.index(name), text, name)


@pytest.mark.parametrize(
    ("text", "shape"),
    [
        ("x = total(1)", Shape.CALL),
        ("total <int>(1)", Shape.CALL),
        ("total!(x)", Shape.CALL),
        ("total<Map<K, V> >(1)", Shape.OTHER),  # only one pair of brackets is read
        ("a = total < b; c > (d)", Shape.CALL),  # as the pattern has it: the first ``>`` stands before a bracket
        ("a = total < b > c, d > (e)", Shape.OTHER),
        ("@pkg.total", Shape.DECORATOR),
        ("@a.b(total)", Shape.OTHER),
        ("@total", Shape.DECORATOR),
        ("f(total)", Shape.OTHER),
    ],
)
def test_use_shape_reads_the_characters_around_the_name(text: str, shape: Shape) -> None:
    assert use_shape(match(text)) == shape


class _Text(str):
    """A line that counts the characters which are read of it."""

    read = 0

    def __getitem__(self, at):  # type: ignore[no-untyped-def]
        part = super().__getitem__(at)
        _Text.read += len(part)
        return part

    def _over(self, name: str, *args):  # type: ignore[no-untyped-def]
        _Text.read += len(range(*slice(*args[1:3]).indices(len(self)))) if len(args) > 1 else len(self)
        return getattr(super(), name)(*args)

    def find(self, *args):  # type: ignore[no-untyped-def]
        return self._over("find", *args)

    def rfind(self, *args):  # type: ignore[no-untyped-def]
        return self._over("rfind", *args)

    def strip(self, *args):  # type: ignore[no-untyped-def]
        return self._over("strip")


class _Pattern:
    """A pattern that counts what it searches; one that only looks at a place (``match``) counts what it matched."""

    def __init__(self, pattern: re.Pattern[str]) -> None:
        self.pattern = pattern

    def search(self, text: str, start: int = 0, end: int | None = None) -> re.Match[str] | None:
        _Text.read += (len(text) if end is None else end) - start
        return self.pattern.search(text, start, len(text) if end is None else end)

    def finditer(self, text: str) -> Iterator[re.Match[str]]:
        _Text.read += len(text)
        return self.pattern.finditer(text)

    def match(self, text: str, start: int = 0) -> re.Match[str] | None:
        found = self.pattern.match(text, start)
        _Text.read += found.end() - start if found else 1
        return found


class _Re:
    escape = staticmethod(re.escape)

    @staticmethod
    def compile(pattern: str) -> _Pattern:
        return _Pattern(re.compile(pattern))

    @staticmethod
    def finditer(pattern: str, text: str) -> Iterator[re.Match[str]]:
        return _Re.compile(pattern).finditer(text)

    @staticmethod
    def search(pattern: str, text: str) -> re.Match[str] | None:
        return _Re.compile(pattern).search(text)


@pytest.mark.parametrize(
    "around",
    ["a.b(c)[d].total(1),", "fn total <x, ", "'total' + `${total}` /* total */ ", "\u00e9 total ", "import total as t "],
    ids=["members", "keywords", "strings", "other-letters", "imports"],
)
def test_a_line_is_read_once_however_many_places_of_the_name_it_holds(monkeypatch: pytest.MonkeyPatch, around: str) -> None:
    for name, pattern in vars(source).copy().items():
        if isinstance(pattern, re.Pattern):
            monkeypatch.setattr(source, name, _Pattern(pattern))
    monkeypatch.setattr(source, "re", _Re)

    def read_of_each_character(times: int) -> float:
        line, _Text.read = _Text(around * times), 0
        view = LineView(slash_comments=True)
        for found in re.finditer(r"\btotal\b", line):
            m = Match("app.js", 1, found.start(), line, "total")
            for ask in (view.text_at, view.defines, view.imports, view.import_alias, view.local, view.stands, use_shape, receiver):
                ask(m)
        return _Text.read / len(line)

    assert read_of_each_character(400) <= 1.1 * read_of_each_character(100)


def test_the_places_of_a_line_share_its_text(tmp_path: Path) -> None:
    (tmp_path / "app.js").write_text("first()\n" + "total(1);" * 50 + "\n\ntotal(2)")
    found = search(tmp_path, ["total"])
    assert [(m.line, m.col) for m in found] == [(2, 9 * i) for i in range(50)] + [(4, 0)]
    assert len({id(m.text) for m in found}) == 2 and found[-1].text == "total(2)"


def test_the_value_of_a_string_is_found_once(monkeypatch: pytest.MonkeyPatch) -> None:
    line, asked, value_of = 'x = "' + "total " * 50 + '"', list[str](), source._literal
    monkeypatch.setattr(source, "_literal", lambda token: asked.append(token) or value_of(token))
    view = PythonView.parse(line + "\n")
    assert view is not None
    assert {view.text_at(Match("x.py", 1, m.start(), line, "total")) for m in re.finditer("total", line)} == {"total " * 50}
    assert len(asked) == 1


@pytest.mark.parametrize(
    ("text", "on"),
    [
        ("total()", ""),
        ("x = self.total()", "self"),
        ("f(a, self.ctx[0].get().total)", "self.ctx[0].get()"),
        ("a.b . total", ""),  # a blank ends it
        ("x = a.\u00e9t\u00e9. total", "a.\u00e9t\u00e9"),
        ("...total", ".."),
        (".total", ""),
    ],
)
def test_the_receiver_is_all_that_stands_before_the_last_dot(text: str, on: str) -> None:
    assert receiver(match(text)) == on


@pytest.mark.parametrize(
    ("text", "seen_as"),
    [
        ("x = total()", None),  # code
        (r"x = 'it\'s the total'", ""),  # an escaped quote: in a string, its value is not known
        (r"x = 'it\'s'; total()", None),
        ("x = `a ${b} total`", "a ${b} total"),
        ("x = `a ${b + total}`", None),
        ("// the total", ""),  # a comment
        ("  * the total", ""),  # a block comment's continuation
        ("-- the total", ""),
        ('k = "total"', "total"),  # inside a one-line literal: its value
        ('msg = "the total is"', "the total is"),
    ],
)
def test_line_view_tells_text_from_code(text: str, seen_as: str | None) -> None:
    assert LineView().text_at(match(text)) == seen_as


def test_python_view_reads_scopes_and_strings_from_the_parser() -> None:
    view = PythonView.parse('def outer():\n    def total():\n        return "total"\n')
    assert view is not None
    assert view.enclosing(3) == "outer.total"
    assert view.defines(Match("x", 2, 8, "    def total():", "total"))
    assert view.text_at(Match("x", 3, 16, '        return "total"', "total")) == "total"


def test_python_view_is_none_for_a_file_that_does_not_parse() -> None:
    assert PythonView.parse("def (:\n") is None


def test_files_git_lists_are_searched_even_under_a_build_folder_but_never_the_graphs_own(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    (tmp_path / "lib" / "build").mkdir(parents=True)
    (tmp_path / "lib" / "build" / "tool.py").write_text("total()\n")
    (tmp_path / ".code-intel").mkdir()
    (tmp_path / ".code-intel" / "names.json").write_text('["total"]\n')
    assert [m.path for m in search(tmp_path, ["total"])] == ["lib/build/tool.py"]


def test_a_submodule_is_searched_with_the_repository(tmp_path: Path) -> None:
    for folder in (tmp_path, tmp_path / "vendor" / "sums"):
        folder.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    (tmp_path / "vendor" / "sums" / "a.py").write_text("total()\n")
    subprocess.run(["git", "add", "a.py"], cwd=tmp_path / "vendor" / "sums", check=True)
    who = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", *who, "commit", "-q", "-m", "sums"], cwd=tmp_path / "vendor" / "sums", check=True)
    assert search(tmp_path, ["total"]) == []  # a repository of its own that this one does not hold, as a work tree inside it
    subprocess.run(["git", "add", "vendor/sums"], cwd=tmp_path, check=True, capture_output=True)
    assert [m.path for m in search(tmp_path, ["total"])] == ["vendor/sums/a.py"]


def test_a_file_too_big_to_hold_gives_each_place_with_the_text_around(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(source, "MAX_FILE_BYTES", 100)
    (tmp_path / "data.js").write_text("é = 1\n" + "x" * 5_000 + " total(1) total(2)" + "y" * 5_000 + "\n\nsubtotal\ntotal")
    *both, last = search(tmp_path, ["total"])  # all of the file can be one line
    assert [(m.line, m.text[m.col :][:8]) for m in both] == [(2, "total(1)"), (2, "total(2)")] and (last.line, last.text) == (5, "total")
    assert len(both[0].text) < 2_000


def test_a_piece_of_a_word_is_found_in_any_case_and_in_a_file_too_big_to_hold_as_in_a_small_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "data.js").write_text("İé = Orders\n\n/ORDERS/5 reorders, order\n" + "lastOrder" * 9)
    found = pieces(tmp_path, ["order", "orders"])
    assert [(m.line, m.text[m.col : m.col + len(m.name)]) for m in found[:3]] == [(1, "Order"), (1, "Orders"), (3, "ORDER")] and len(
        found
    ) == 16
    monkeypatch.setattr(source, "MAX_FILE_BYTES", 10)
    for bytes_at_one_time in (1, 7, 1_000):
        monkeypatch.setattr(source, "_PART", bytes_at_one_time)
        assert pieces(tmp_path, ["order", "orders"]) == found


def test_line_numbers_count_newlines_only_as_the_parser_does(tmp_path: Path) -> None:
    (tmp_path / "a.py").write_text("x = 1\f\ny = 2\ntotal()\n")  # a form feed is not a line break to Python
    assert [m.line for m in search(tmp_path, ["total"])] == [3]


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("lib.rs", "let x: Foo<'a> = total(x);"),  # a Rust lifetime opens no string
        ("lib.c", "*out = total(x);"),  # a pointer write, not a comment line
        ("lib.c", "#define T total(x)"),  # the preprocessor, not a comment
        ("lib.c", "--n; total();"),
        ("app.js", "const s = `${total(x)}`;"),  # a template substitution is code
        ("tool.py", "n = a // total(b)"),  # Python's // divides (a file that does not parse falls back to lines)
        ("app.js", 'u = "http://x/" + total(1);'),  # // inside a string
        ("app.js", "/* a */ total(1);"),  # a block comment closed before the name
        ("app.js", "f('/*'); total(1);"),  # and one that a string holds
    ],
)
def test_line_patterns_never_read_code_as_prose(path: str, text: str) -> None:
    assert view_of(Path("."), path, {}).text_at(match(text)) is None


@pytest.mark.parametrize(
    ("path", "text"),
    [
        ("app.js", "var t; // run in total order"),
        ("main.go", "x := 1 /* the total */"),
        ("Lib.java", 'int x = f("a"); // total'),
        ("lib.rs", "let x = 1; // total"),
        ("app.js", "f('//', 1); /* a */ g(); /* total"),  # the comment that is still open
    ],
)
def test_a_trailing_comment_is_prose(path: str, text: str) -> None:
    assert view_of(Path("."), path, {}).text_at(match(text)) == ""


SCOPES = """from lib import total
def sort(items, total=False):
    if not total:
        return sorted(items, total=total)
def view(request, total=total):
    return request
def fetch():
    from lib import total
    return total(1)
def reset():
    global total
    total = None
def squares(xs):
    sums = [total for total in xs]
    return total(sums)
class Report:
    total = total
    def run(self):
        return total(2)
def outer(total):
    def inner():
        return total()
    return inner
"""


@pytest.mark.parametrize(
    ("needle", "nth", "local"),
    [
        ("def sort(items, total=False)", 0, True),  # a parameter
        ("if not total:", 0, True),  # the parameter, used
        ("sorted(items, total=total)", 0, True),  # a keyword label
        ("sorted(items, total=total)", 1, True),  # the parameter, passed on
        ("def view(request, total=total)", 1, False),  # a default runs in the scope around: the module's total
        ("return total(1)", 0, False),  # the function imports it: may be the target
        ("total = None", 0, False),  # declared global
        ("sums = [total for total in xs]", 0, True),  # a comprehension's own variable
        ("return total(sums)", 0, False),  # ... which does not leak into the function
        ("    total = total", 0, False),  # a class attribute: may be an override
        ("return total(2)", 0, False),  # a method does not see its class's names
        ("return total()", 0, True),  # an enclosing function's parameter
    ],
)
def test_python_scopes_decide_which_uses_are_local(needle: str, nth: int, local: bool) -> None:
    view = PythonView.parse(SCOPES)
    assert view is not None
    number, line = next((n, t) for n, t in enumerate(SCOPES.split("\n"), 1) if needle in t)
    col = [m.start() for m in re.finditer(r"\btotal\b", line)][nth]
    assert view.local(Match("a.py", number, col, line, "total")) is local


@pytest.mark.parametrize("before", ['"é"; ', '"日本"; ', "'\U0001f600'; "])
def test_a_local_use_after_non_ascii_text_on_its_line_is_still_local(before: str) -> None:
    # The parser counts columns in UTF-8 bytes, a match in characters: the two differ after any non-ASCII text.
    line = f"    s = {before}total = 1"
    view = PythonView.parse(f"def f():\n{line}\n    return total\n")
    assert view is not None and view.local(Match("a.py", 2, line.index("total"), line, "total"))


def test_each_string_of_a_line_has_its_own_value() -> None:
    line = 'x = ["a total", total, "total", "b"] # total'
    view = PythonView.parse(line + "\n")
    assert view is not None
    assert [view.text_at(Match("x.py", 1, m.start(), line, "total")) for m in re.finditer("total", line)] == ["a total", None, "total", ""]


def test_a_call_inside_an_f_string_is_code() -> None:
    view = PythonView.parse('x = f"{total(1)}"\n')
    assert view is not None and view.text_at(match('x = f"{total(1)}"')) is None


@pytest.mark.parametrize(
    "text", ["pub fn total(x: u32) -> u32 {", "func (s *S) total() int {", "export async function total() {", "class total:"]
)
def test_a_defining_keyword_right_before_the_name_makes_it_a_definition(text: str) -> None:
    assert LineView().defines(match(text))


def test_a_method_the_graph_starts_on_this_line_is_a_definition_where_no_keyword_says_so() -> None:
    assert LineView(def_starts={1: {"total"}}).defines(match("  total(x) {"))
    assert not LineView().defines(match("  total(x) {"))


def test_only_the_name_a_def_introduces_is_its_definition() -> None:
    text = "    def total(self): return self.inner.total()"
    view = PythonView.parse("class C:\n" + text + "\n")
    first, second = (Match("x", 2, col, text, "total") for col in (text.index("total"), text.rindex("total")))
    assert view is not None and view.defines(first) and not view.defines(second)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="3.11 has one token for a whole f-string")
def test_an_f_string_prefix_is_not_a_use_of_a_name_f() -> None:
    line = 'x = f"{f(1)}"'
    view = PythonView.parse(line + "\n")
    assert view is not None
    assert view.text_at(Match("x.py", 1, 4, line, "f")) == ""  # the prefix
    assert view.text_at(Match("x.py", 1, 7, line, "f")) is None  # the call
