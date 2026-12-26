"""``pr`` and ``prepush`` have the graph of the open code. A review of a change that ends in that code takes it, and makes none again."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.commands import cli
from code_intel.freshness.revisions import resolve_graph
from code_intel.review import refresh, snapshot
from code_intel.review.snapshot import SnapshotBuilder, review_cache
from code_intel.tests.differential import Repo

FILES = {
    "price.py": "def price(item):\n    return item\n",
    "cart.py": "from price import price\n\n\ndef total(a, b):\n    return price(a) + price(b)\n",
    ".gitignore": ".code-intel/\n",
}
#: The price asks for more now, and those who ask for it do not know: something to tell.
EDITS = {"price.py": "def price(item, rate):\n    return item * rate\n"}
#: A file that the change leaves as it is.
CART = "cart.py"
PR = ("pr", "--base", "main", "--head", "next")


@pytest.fixture
def shop(tmp_path: Path) -> Repo:
    """A project that was built, and then changed on a branch."""
    repo = Repo(tmp_path / "shop")
    for name, text in FILES.items():
        repo.write(name, text)
    repo.commit("a shop")
    _build(repo)
    repo.git("checkout", "-q", "-b", "next")
    for name, text in EDITS.items():
        repo.write(name, text)
    return repo


def _build(repo: Repo, *more: str) -> None:
    done = CliRunner().invoke(cli, ["build", "--repo", str(repo.path), *more])
    assert done.exit_code == 0, done.output


def _asked(repo: Repo, words: tuple[str, ...]) -> dict[str, object]:
    done = CliRunner().invoke(cli, [*words, "--json", "--repo", str(repo.path), "--db", str(_db(repo))], catch_exceptions=False)
    assert done.exit_code == 0, done.output
    report = json.loads(re.sub(r'"(elapsed_ms|seconds)": [\d.]+', '"took": 0', done.stdout))
    assert "error" not in report["checks"] and report["findings"]
    return report


def _db(repo: Repo) -> Path:
    return repo.path / ".code-intel/graph.db"


@pytest.mark.parametrize(
    ("where", "words", "worked_out"),
    [
        ("committed", PR, []),
        ("committed and built", PR, []),
        ("open", ("prepush", "--base", "main"), []),
        ("beside a hidden edit", PR, ["built"]),  # the base: this review is of a copy of the project, with no kept graph in it
        ("beside an open edit", PR, ["updated"]),  # the graph is of other code than the change
        ("a branch that is not open", PR, ["updated"]),
    ],
    ids=lambda given: given if isinstance(given, str) else "",
)
def test_the_review_takes_the_graph_that_pr_has(
    shop: Repo, monkeypatch: pytest.MonkeyPatch, where: str, words: tuple[str, ...], worked_out: list[str]
) -> None:
    if where != "open":
        shop.commit("a rate")
    if where == "committed and built":
        _build(shop, "--incremental")
    elif where == "beside a hidden edit":
        shop.git("update-index", "--skip-worktree", CART)
        shop.write(CART, FILES[CART] + "\n")
    elif where == "beside an open edit":
        shop.write(CART, FILES[CART] + "\n")
    elif where == "a branch that is not open":
        shop.git("checkout", "-q", "main")
    before = shop.path.parent / "before"
    shutil.copytree(shop.path / ".code-intel", before)
    again, updated, built = list[str](), refresh.update, snapshot.build_graph
    monkeypatch.setattr(refresh, "update", lambda *given: again.append("updated") or updated(*given))
    monkeypatch.setattr(snapshot, "build_graph", lambda *given: again.append("built") or built(*given))
    handed_over = _asked(shop, words)
    assert again == worked_out
    again.clear()
    shutil.rmtree(shop.path / ".code-intel")
    shutil.copytree(before, shop.path / ".code-intel")
    monkeypatch.setattr(snapshot, "_handed_over", lambda *_given: None)
    assert _asked(shop, words) == handed_over
    assert again == [*(["built"] if where == "beside a hidden edit" else []), "updated"]


def test_where_the_graph_that_is_handed_over_cannot_be_read_the_base_is_at_hand(shop: Repo) -> None:
    shop.commit("a rate")
    _build(shop, "--incremental")
    ready = resolve_graph(_db(shop))
    ready.write_bytes(b"torn")
    said = list[str]()
    with SnapshotBuilder(shop.path, review_cache(shop.path), said.append, ready) as builder:
        builder.pair("main", "next")
    base, head = (shop.git("rev-parse", ref).strip()[:12] for ref in ("main", "next"))
    assert said[-1] == f"Review graph refreshed from {base} to {head}"
