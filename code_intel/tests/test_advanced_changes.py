"""changes: what changed in and around a symbol, a file or a folder since a date or a ref, on a shop's history."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.advanced.changes import _epoch, changes, format_changes
from code_intel.advanced.mcp import register_advanced_tools
from code_intel.constants import NodeKind
from code_intel.db import KuzuAdapter
from code_intel.models import Node
from code_intel.tests.conftest import GitRepo
from code_intel.tests.graph_fixture import build_python_graph

MONEY = (
    "def round_money(x):\n    return round(x, 2)\n\n\n"
    "def apply_discount(total, code):\n"
    "    if code == 'SAVE10':\n        return round_money(total * 0.9)\n    return round_money(total)\n"
)
MONEY_SAVE20 = MONEY.replace(
    "    return round_money(total)\n", "    if code == 'SAVE20':\n        return round_money(total * 0.8)\n    return round_money(total)\n"
)
CART = (
    "from shop.money import apply_discount, round_money\n\n\n"
    "class Cart:\n    def __init__(self):\n        self.items = []\n\n"
    "    def total(self):\n        return round_money(sum(self.items))\n\n\n"
    "def cart_total(cart, code=None):\n    return apply_discount(cart.total(), code)\n"
)
CART_ROUNDED = CART.replace(
    "    return apply_discount(cart.total(), code)\n",
    "    subtotal = sum(cart.items)\n    return round_money(apply_discount(subtotal, code))\n",
)
CART_STYLED = CART_ROUNDED.replace("    subtotal = sum(cart.items)\n", "    subtotal = sum(cart.items)  # before the discount\n")
CART_EMPTY = CART_STYLED + "\n\ndef empty_cart():\n    cart = Cart()\n    return cart\n"
CHECKOUT = "from shop.cart import cart_total\n\n\ndef checkout(cart):\n    return cart_total(cart)\n"
TEST = "from shop.cart import Cart, cart_total\n\n\ndef test_total():\n    assert cart_total(Cart()) == 0\n"

# A route's id ends in "/", like a folder's name. It sits on an unchanged line, so no other answer moves.
ROUTE = "endpoint:ANY:/cart/{cart_id}/"
ROUTE_NODE = Node(id=ROUTE, name="/cart/{cart_id}/", kind=NodeKind.ENDPOINT, file_path="shop/checkout.py", start_line=1, end_line=1)

FINAL = {
    "shop/__init__.py": "",
    "shop/money.py": MONEY_SAVE20,
    "shop/cart.py": CART_EMPTY,
    "shop/checkout.py": CHECKOUT,
    "shop/README.md": "# The shop\n",
    "tests/test_cart.py": TEST.replace("== 0", "== 0.0"),
}


@pytest.fixture(scope="module")
def shop(tmp_path_factory) -> tuple[KuzuAdapter, Path, Path, dict[str, str]]:
    repo = GitRepo(tmp_path_factory.mktemp("changes") / "repo")
    files = {"shop/__init__.py": "", "shop/money.py": MONEY, "shop/cart.py": CART, "shop/checkout.py": CHECKOUT, "tests/test_cart.py": TEST}
    history = [
        (files, "feat: the shop", "2024-01-01T12:00:00+00:00"),
        ({"shop/money.py": MONEY_SAVE20}, "fix(money): SAVE20 takes 20 percent off (#12)", "2024-03-01T12:00:00+00:00"),
        (
            {"shop/cart.py": CART_ROUNDED},
            "fix(cart): round the total after the discount (#14)\n\nRounding first lost a cent on SAVE10 orders, because "
            "the discount was taken off a rounded total.",
            "2024-04-01T12:00:00+00:00",
        ),
        ({"shop/cart.py": CART_STYLED}, "style: comment the subtotal", "2024-04-02T12:00:00+00:00"),
        ({"shop/cart.py": CART_EMPTY, "shop/README.md": "# The shop\n"}, "feat(cart): empty_cart (#15)", "2024-05-01T12:00:00+00:00"),
        ({"tests/test_cart.py": FINAL["tests/test_cart.py"]}, "test: a float total", "2024-05-02T12:00:00+00:00"),
    ]
    shas = []
    for written, message, date in history:
        for rel, text in written.items():
            repo.write(rel, text)
        shas.append(repo.commit(message, date))
        if len(shas) == 1:
            repo.git("tag", "v1")
    adapter, db = _graph(repo, FINAL, ROUTE_NODE)
    return adapter, repo.path, db, dict(zip(("intro", "save20", "rounded", "styled", "empty", "test"), shas, strict=True))


def _graph(repo: GitRepo, files: dict[str, str], *extra: Node) -> tuple[KuzuAdapter, Path]:
    """The graph of ``files`` (the repository at HEAD) and ``extra`` nodes, loaded read-only, and where it is."""
    db = repo.path.parent / "graph.db"
    graph = build_python_graph(repo.path, files)
    for node in extra:
        graph.add_node(node)
    writer = KuzuAdapter(db)
    writer.init_db()
    writer.bulk_load(graph)
    del writer
    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    return adapter, db


def _rows(changed) -> list[tuple[str, int, int, bool]]:
    return [(c.node.qualified, c.added, c.removed, c.new) for c in changed]


def test_a_symbols_commits_are_the_ones_that_changed_its_current_lines_newest_first(shop):
    adapter, repo, _, shas = shop
    r = changes(adapter, "cart_total", "v1", repo=repo)
    assert [c.sha for c in r.commits] == [shas["styled"], shas["rounded"]] and r.total_commits == 2
    rounded = r.commits[1]
    assert (rounded.pr, rounded.mechanical, r.commits[0].mechanical) == (14, False, True)
    assert rounded.reasons == ["Rounding first lost a cent on SAVE10 orders, because the discount was taken off a rounded total."]


def test_a_symbols_change_is_counted_on_todays_lines(shop):
    adapter, repo, _, _ = shop
    assert _rows(changes(adapter, "cart_total", "v1", repo=repo).changed) == [("cart_total", 2, 1, False)]


def test_its_callers_and_callees_that_changed_are_listed_and_tests_are_counted(shop):
    adapter, repo, _, _ = shop
    r = changes(adapter, "cart_total", "v1", repo=repo)
    assert [(c.relation, c.node.qualified) for c in r.around] == [("callee", "apply_discount")]
    assert r.tests_around == 1  # test_total changed; checkout, which also calls it, did not


def test_a_symbol_whose_every_line_is_new_is_marked_new(shop):
    adapter, repo, _, _ = shop
    rows = _rows(changes(adapter, "shop/cart.py", "v1", repo=repo).changed)
    assert rows == [("cart_total", 2, 1, False), ("empty_cart", 3, 0, True)]


def test_a_folder_lists_its_commits_its_changed_symbols_and_files_with_no_symbol(shop):
    adapter, repo, _, shas = shop
    r = changes(adapter, "shop", "v1", repo=repo)
    assert r.total_commits == 4 and r.commits[0].sha == shas["empty"]
    # by lines changed: cart_total +2 -1 and empty_cart +3 tie at 3 (then by id), apply_discount +2
    assert [q for q, *_ in _rows(r.changed)] == ["cart_total", "empty_cart", "apply_discount"]
    assert r.other_files == [("added", "shop/README.md")]


def test_a_moved_file_counts_only_its_edits_on_both_sides_of_the_move(git_repo):
    repo = git_repo("moved")
    for rel, text in {"shop/__init__.py": "", "shop/money.py": MONEY, "shop/README.md": "# The shop\n"}.items():
        repo.write(rel, text)
    base = repo.commit("feat: money", "2024-01-01T12:00:00+00:00")
    repo.write("shop/money.py", MONEY_SAVE20)
    edit = repo.commit("fix(money): SAVE20 (#12)", "2024-02-01T12:00:00+00:00")
    repo.move("shop/money.py", "core/money.py")
    repo.move("shop/README.md", "core/README.md")
    move = repo.commit("refactor: money moves to core", "2024-03-01T12:00:00+00:00")
    adapter, _ = _graph(repo, {"shop/__init__.py": "", "core/money.py": MONEY_SAVE20, "core/README.md": "# The shop\n"})
    r = changes(adapter, "core", base, repo=repo.path)
    # git pairs a rename only with both sides in the pathspec: read under core/ alone, round_money would be "new"
    assert _rows(r.changed) == [("apply_discount", 2, 0, False)]
    assert r.other_files == [("renamed", "core/README.md")]
    # the edit was made under shop/, before the move: its lines count above, so it is listed
    assert ([c.sha for c in r.commits], r.total_commits) == ([move, edit], 2)
    # the other side: under shop/, the files that left are not "deleted" (git pairs them with where they went)
    out = changes(adapter, "shop", base, repo=repo.path)
    assert (out.changed, out.other_files, out.total_commits) == ([], [], 2)


def test_a_date_opens_the_window_at_the_last_commit_before_it(shop):
    adapter, repo, _, shas = shop
    r = changes(adapter, "", "2024-03-15", repo=repo)
    assert r.window is not None and r.window.sha == shas["save20"]
    assert r.window.label == f"2024-03-15 (2024-03-15: from {shas['save20'][:10]}, the last commit before it)"
    assert r.total_commits == 4


@pytest.fixture
def dst_zone(monkeypatch):
    """Local time in America/Los_Angeles, a zone with daylight saving: 2024-03-15 is in daylight time (UTC-7) and the
    winter is not (UTC-8), so a date read at today's offset, or at the current time of day, lands on another instant."""
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


@pytest.mark.parametrize(
    ("since", "utc"),
    [
        ("2024-03-15", "2024-03-15T07:00:00"),  # its midnight, in daylight time
        ("2024-03-15 12:30", "2024-03-15T19:30:00"),
        ("2024-03-15T12:30:05", "2024-03-15T19:30:05"),
        ("2024-01-15", "2024-01-15T08:00:00"),  # its midnight, in winter time
    ],
)
def test_a_calendar_date_is_its_own_local_time_whatever_the_hour_it_is_read(shop, dst_zone, since, utc):
    _, repo, _, _ = shop
    assert _epoch(repo, since) == int(datetime.fromisoformat(utc).replace(tzinfo=UTC).timestamp())


def test_the_window_and_its_label_name_the_date_given_whatever_the_hour(shop, dst_zone):
    adapter, repo, _, shas = shop
    r = changes(adapter, "", "2024-03-15", repo=repo)
    assert r.window is not None and r.window.sha == shas["save20"]
    assert r.window.label.startswith("2024-03-15 (2024-03-15: from ")


def test_a_date_before_the_first_commit_takes_the_whole_history(shop):
    adapter, repo, _, _ = shop
    r = changes(adapter, "", "2023-01-01", repo=repo)
    assert r.window is not None and r.window.label.endswith("before the first commit)") and r.total_commits == 6


@pytest.mark.parametrize(
    ("since", "error"),
    [
        ("garbage words", "cannot read 'garbage words' as a ref or a past date"),
        ("v9", "unknown ref: 'v9' (a date reads like '30 days ago' or '2026-11-01')"),
        ("v1..HEAD", "since takes one ref or a date, not a range: 'v1..HEAD'"),
    ],
)
def test_since_is_a_ref_or_a_past_date_and_nothing_else(shop, since, error):
    adapter, repo, _, _ = shop
    assert changes(adapter, "cart_total", since, repo=repo).error.startswith(error)


def test_a_route_whose_id_ends_in_a_slash_is_a_symbol_and_a_missing_folder_still_says_so(shop):
    adapter, repo, _, _ = shop
    r = changes(adapter, ROUTE, "v1", repo=repo)
    assert (r.error, r.area.kind if r.area else None) == ("", "symbol")
    assert changes(adapter, "nowhere/", "v1", repo=repo).error == "no folder 'nowhere/' in the graph"


def test_an_unknown_target_says_so(shop):
    adapter, repo, _, _ = shop
    assert changes(adapter, "no_such_thing", "v1", repo=repo).error.startswith("No symbol matches target")


def test_an_empty_window_says_nothing_changed(shop):
    adapter, repo, _, _ = shop
    text = format_changes(changes(adapter, "shop", "HEAD", repo=repo))
    assert text.endswith("\nNothing changed in that window.")


def test_the_answer_folds_mechanical_commits_and_cites_the_pr(shop):
    adapter, repo, _, shas = shop
    text = format_changes(changes(adapter, "cart_total", "v1", repo=repo))
    assert f"2 commits touched it (1 mechanical folded), newest first:\n  {shas['rounded'][:10]} 2024-04-01 " in text
    assert "fix(cart): round the total after the discount (#14)\n      Rounding first lost a cent" in text
    assert "  callee apply_discount  shop/money.py:5  +2 -0\n  (1 test calling it changed too)" in text


def test_json_holds_every_part(shop):
    adapter, repo, _, _ = shop
    data = json.loads(json.dumps(changes(adapter, "cart_total", "v1", repo=repo).as_dict()))
    assert data["target"]["kind"] == "symbol" and data["total_commits"] == 2 and data["tests_around"] == 1
    assert data["changed"][0]["added"] == 2 and data["around"][0]["relation"] == "callee"


def test_the_cli_and_the_mcp_tool_give_the_answer_the_function_gives(shop):
    from code_intel.advanced.cli import changes_cmd

    adapter, repo, db, _ = shop
    text = format_changes(changes(adapter, "cart_total", "v1", repo=repo))
    cli = CliRunner().invoke(changes_cmd, ["cart_total", "--since", "v1", "--db", str(db), "--repo", str(repo)])
    assert (cli.exit_code, cli.stdout) == (0, text + "\n")
    bad = CliRunner().invoke(changes_cmd, ["cart_total", "--since", "v9", "--db", str(db), "--repo", str(repo)])
    assert bad.exit_code == 2

    tools = {}

    class _Server:
        def add_tool(self, fn, name):
            tools[name] = fn

    assert register_advanced_tools(_Server(), adapter, repo_path=str(repo), enabled=["changes"]) == ["changes"]
    assert asyncio.run(tools["changes"]("cart_total", "v1")) == text
