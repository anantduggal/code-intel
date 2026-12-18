"""A finding's blast radius (``code_intel.review.blast``): the facts a risk ranking reads about how far a finding's
changed symbol reaches. They are facts only, with no weights and no model.

A synthetic stock app. The change edits ``reserve``, which writes ``Item.reserved``. ``place`` calls it, and the
exported ``submit`` and the route handler ``reserve_view`` call ``place``; ``main`` calls ``submit``, three calls away.
``summary`` reads ``.reserved`` and a test calls ``reserve``. The change also deletes ``release``, which ``cancel``
still calls.

Planted: the callers within two calls; the entry points among them (the export and the route); the test; the field
another module reads; the deleted function's callers in the base graph.

Negative controls: ``main``, three calls away, is not counted; the test is not a caller; a place in an unchanged
function, or in no function, gets an empty radius; a walk stopped by the cap says so.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.review import blast as blast_mod
from code_intel.review import data_sites
from code_intel.review.blast import Blast, blast, blast_all
from code_intel.review.engine import review

STOCK = """\
class Item:
    def __init__(self, qty):
        self.qty = qty
        self.reserved = 0


def reserve(item, n):
    item.reserved += n
    return item.qty - item.reserved


def release(item, n):
    item.reserved -= n


def restock(item, n):
    item.qty += n
"""
STOCK_HEAD = STOCK.replace("    item.reserved += n\n", "    item.reserved = item.reserved + max(n, 0)\n").replace(
    "def release(item, n):\n    item.reserved -= n\n\n\n", ""
)
ORDERS = """\
from inv.stock import release, reserve


def place(item, n):
    left = reserve(item, n)
    return left >= 0


def cancel(item, n):
    release(item, n)
"""
API = """\
from inv.orders import place


def submit(item):
    return place(item, 1)
"""
INIT = """\
from inv.api import submit

__all__ = ["submit"]
"""
WEB = """\
from flask import Flask

from inv.orders import place
from inv.stock import Item

app = Flask(__name__)


@app.route("/reserve", methods=["POST"])
def reserve_view():
    return {"ok": place(Item(1), 1)}
"""
CLI = """\
from inv.api import submit
from inv.stock import Item


def main():
    submit(Item(3))
"""
REPORT = """\
def summary(item):
    return item.reserved
"""
TEST = """\
from inv.stock import Item, reserve


def test_reserve():
    assert reserve(Item(2), 1) == 1
"""


@pytest.fixture
def stock(git_repo):
    repo = git_repo("stock")
    files = {
        "pyproject.toml": '[project]\nname = "inv"\nversion = "0.1"\ndependencies = ["flask"]\n',
        "inv/__init__.py": INIT,
        "inv/stock.py": STOCK,
        "inv/orders.py": ORDERS,
        "inv/api.py": API,
        "inv/web.py": WEB,
        "inv/cli.py": CLI,
        "inv/report.py": REPORT,
        "tests/test_stock.py": TEST,
    }
    for path, text in files.items():
        repo.write(path, text)
    base = repo.commit("base")
    repo.write("inv/stock.py", STOCK_HEAD)
    head = repo.commit("head")
    return repo, base, head, review(repo.path, f"{base}..{head}", cache_dir=None)


def _line(text: str, needle: str) -> int:
    return next(i for i, line in enumerate(text.splitlines(), 1) if needle in line)


def test_a_finding_in_a_changed_function_gets_what_it_reaches_within_two_calls(stock):
    *_, report = stock
    b = blast(report, "inv/stock.py", _line(STOCK_HEAD, "item.reserved = "))

    assert b.symbol == "inv/stock.py:reserve:Function" and not b.depth_cut
    assert (b.callers, b.caller_files, b.outside_diff) == (3, 3, 3)  # place, then submit and reserve_view; not main
    assert (b.entry_points, sorted(b.entry_names)) == (2, ["inv.api.submit", "inv.web.reserve_view"])
    assert b.tests >= 1
    assert (b.data_paths, b.data_names) == (1, (".reserved",))
    assert b.to_dict() == {
        "symbol": b.symbol,
        "callers": 3,
        "caller_files": 3,
        "outside_diff": 3,
        "entry_points": 2,
        "entry_names": list(b.entry_names),
        "tests": b.tests,
        "data_paths": 1,
        "data_names": [".reserved"],
        "depth_cut": False,
    }


def test_a_base_line_of_a_deleted_function_reaches_its_callers_in_the_base_graph(stock):
    *_, report = stock
    b = blast(report, "inv/stock.py", _line(STOCK, "item.reserved -= n"), side="LEFT")
    assert b.symbol == "inv/stock.py:release:Function" and (b.callers, b.caller_files) == (1, 1)


@pytest.mark.parametrize(("path", "needle"), [("inv/stock.py", "item.qty += n"), ("inv/stock.py", "class Item")])
def test_a_place_outside_every_changed_function_gets_an_empty_radius_not_a_guess(stock, path, needle):
    *_, report = stock
    assert blast(report, path, _line(STOCK_HEAD, needle)) == Blast()
    assert blast(report, "inv/nowhere.py", 3) == Blast() and blast(report, "inv/stock.py", None) == Blast()


def test_a_stored_line_written_as_digits_is_that_line_and_any_other_non_number_is_no_place(stock):
    *_, report = stock
    at = _line(STOCK_HEAD, "item.reserved = ")
    assert blast(report, "inv/stock.py", str(at)) == blast(report, "inv/stock.py", at) != Blast()
    assert blast(report, "inv/stock.py", "12a") == blast(report, "inv/stock.py", True) == Blast()


def test_a_walk_the_cap_stops_says_so(stock, monkeypatch):
    *_, report = stock
    monkeypatch.setattr(blast_mod, "MAX_CALLERS", 1)
    b = blast(report, "inv/stock.py", _line(STOCK_HEAD, "item.reserved = "))
    assert b.callers == 1 and b.depth_cut


def test_one_batch_shares_the_walk_and_gives_each_finding_what_it_alone_would_get(stock, monkeypatch):
    *_, report = stock
    calls = []
    find = data_sites.find
    monkeypatch.setattr(data_sites, "find", lambda ctx: calls.append(1) or find(ctx))
    issues = [
        {"path": "inv/stock.py", "line": _line(STOCK_HEAD, "item.reserved = ")},
        {"path": "inv/stock.py", "line": _line(STOCK, "item.reserved -= n"), "side": "LEFT"},
        {"path": "inv/stock.py", "line": _line(STOCK_HEAD, "item.qty += n")},
        {"path": "inv/api.py"},
    ]
    out = blast_all(report, issues)
    assert len(calls) == 1
    assert out == [blast(report, i["path"], i.get("line"), side=i.get("side", "")) for i in issues]
    assert "blast_s" in report.stats


def test_review_blast_adds_each_stored_findings_radius_and_changes_nothing_else(stock, tmp_path):
    repo, base, head, report = stock
    stored = {
        "issues": [{"path": "inv/stock.py", "line": _line(STOCK_HEAD, "item.reserved = "), "what": "x"}],
        "graph_findings": [{"path": "inv/stock.py", "line": _line(STOCK_HEAD, "item.qty += n")}],
        "other": 1,
    }
    src = tmp_path / "found.json"
    src.write_text(json.dumps(stored))

    res = CliRunner().invoke(cli, ["review-blast", f"{base}..{head}", "--repo", str(repo.path), "--no-cache", "--findings", str(src)])
    assert res.exit_code == 0, res.output
    out = json.loads(res.output)

    [issue], [finding] = out["issues"], out["graph_findings"]
    assert issue["blast"] == blast(report, issue["path"], issue["line"]).to_dict() and issue["what"] == "x"
    assert finding["blast"] == Blast().to_dict()
    assert {k: v for k, v in out.items() if k not in ("issues", "graph_findings")} == {"other": 1}
    assert [{k: v for k, v in i.items() if k != "blast"} for i in out["issues"]] == stored["issues"]
