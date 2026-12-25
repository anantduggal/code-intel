"""A two-commit shop repo with a real graph, for the diff report, the human CLI and the PR comment.

Base commit: a cart with ``price_of`` <- ``cart_total`` <- ``checkout``, a test that reaches it, and two
``format_price`` helpers (an ambiguous name). Head commit (the "pull request"): ``price_of`` gets a one-line
change, and ``legacy_discount`` -- called by nothing -- is added to an existing file.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping
from pathlib import Path

from code_intel.tests.graph_fixture import build_python_graph, write_repo
from code_intel.tests.hermetic_git import GIT_SETTINGS

GIT_ENV = {
    **os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS, "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.com",
    "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.com",
}

CART_BASE = '''"""Cart pricing."""


def price_of(product):
    """Unit price of a product."""
    return product["price"]


def cart_total(items):
    return sum(price_of(p) * q for p, q in items)


def format_price(value):
    return f"${value:.2f}"
'''

CART_HEAD = '''"""Cart pricing."""


def price_of(product):
    """Unit price of a product."""
    return round(product["price"] * (1 - product.get("discount", 0)), 2)


def cart_total(items):
    return sum(price_of(p) * q for p, q in items)


def format_price(value):
    return f"${value:.2f}"


def legacy_discount(product):
    return product.get("old_discount", 0)
'''

CHECKOUT = '''from shop.cart import cart_total


def checkout(items):
    total = cart_total(items)
    return {"total": total}


def receipt(items):
    return checkout(items)["total"]
'''

REPORTS = '''def format_price(value):
    return str(value)
'''

TEST_CART = '''from shop.cart import cart_total


def test_cart_total_empty():
    assert cart_total([]) == 0
'''

BASE_FILES = {
    "shop/__init__.py": "",
    "shop/cart.py": CART_BASE,
    "shop/checkout.py": CHECKOUT,
    "shop/reports.py": REPORTS,
    "tests/__init__.py": "",
    "tests/test_cart.py": TEST_CART,
}
HEAD_FILES = {**BASE_FILES, "shop/cart.py": CART_HEAD}


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True, env=GIT_ENV).stdout


def make_shop_pr_repo(root: Path) -> Path:
    """Write the repo with a base commit and a head commit on top; return the root."""
    write_repo(root, BASE_FILES)
    git(root, "commit", "-q", "-m", "base")
    git(root, "branch", "-q", "-M", "main")
    git(root, "checkout", "-q", "-b", "feature")
    return root


def build_head_db(root: Path, db_dir: Path):
    """Build the head-side graph, commit the head, and load the graph into a store; return its path."""
    graph = build_python_graph(root, HEAD_FILES)
    git(root, "commit", "-q", "-am", "feature: discounted prices")
    return load_graph_db(graph, db_dir / "graph.db")


def load_graph_db(graph, db_path: Path) -> Path:
    """Load *graph* into a new store at *db_path* (its folder must exist); return the path."""
    from code_intel.db import GraphStore

    adapter = GraphStore(db_path)
    adapter.init_db()
    adapter.bulk_load(graph)
    del adapter  # closes the DB, so the CLI under test can open it
    return db_path


_DEFINED = re.compile(r"\b(?:def|class|fn|function|func(?: \([^)]*\))?) (\w+)")


def assert_none_answers_for_another(cases: Mapping[str, tuple[Mapping[str, str | None], Mapping[str, str | None]]]) -> None:
    """For *cases* (files before and after) that stand side by side in one repository: what goes from a file of one is defined in no other,
    where it could be taken for the one that is gone."""
    has = {case: {name for side in sides for text in side.values() for name in _DEFINED.findall(text or "")} for case, sides in cases.items()}
    for case, (before, after) in cases.items():
        gone = {name for path, text in before.items() for name in set(_DEFINED.findall(text or "")) - set(_DEFINED.findall(after.get(path) or ""))}
        shared = {other: sorted(gone & names) for other, names in has.items() if other != case and gone & names}
        assert not shared, f"{case!r} loses a name that these cases define, too: give it one of its own: {shared}"
