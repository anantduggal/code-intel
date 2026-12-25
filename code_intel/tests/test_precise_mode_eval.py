"""The precise-mode grader (eval/precise_mode.py) names edges the way its ground truths do, on a hand-written index."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from code_intel.tests.test_scip_overlay import SOURCES, _encode, _index
from eval.precise_mode import graph, label_names, mod_of, precise_graph, pycg_names, run_index, scip_call_edges

pytestmark = pytest.mark.measuring


def _repo(tmp_path: Path, git_repo) -> tuple[Path, Path]:
    repo = git_repo("shop")
    for rel, text in SOURCES.items():
        repo.write(rel, text)
    repo.commit("shop")
    index = tmp_path / "index.scip"
    index.write_bytes(_encode(_index()))
    return repo.path, index


def test_module_names_follow_pycg() -> None:
    assert (mod_of("shop/__init__.py"), mod_of("shop/cart.py"), mod_of("main.py")) == ("shop", "shop.cart", "main")


def test_the_index_alone_in_both_namings(tmp_path: Path, git_repo) -> None:
    root, index = _repo(tmp_path, git_repo)
    sheets, _ = scip_call_edges(index, root, sep=":", class_calls="class")
    assert ("shop.checkout:checkout", "shop.cart:Cart.total") in sheets  # cart.total() on an untyped parameter
    assert ("shop.checkout", "shop.checkout:audit") in sheets  # a decorator runs in the module
    assert ("shop.checkout:receipt", "shop.cart:Cart") in sheets  # a call to a class targets the class
    assert not any(t == "shop.cart:Cart.size" for _s, t in sheets)  # `@size.setter` and `def size(` are not calls
    pycg, notes = scip_call_edges(index, root)
    assert ("shop.checkout.checkout", "shop.cart.Cart.total") in pycg
    assert notes["class_call_without_init"] == 1  # Cart() names Cart.__init__ in PyCG, and Cart has none


def test_the_graph_with_and_without_the_overlay(tmp_path: Path, git_repo) -> None:
    root, index = _repo(tmp_path, git_repo)
    plain = graph(root)
    precise, stats = precise_graph(root, index)
    assert stats.added == 1
    assert ("shop.checkout:checkout", "shop.cart:Cart.total") in label_names(precise)
    assert ("shop.checkout:checkout", "shop.cart:Invoice.total") in label_names(plain) - label_names(precise)
    edges, nameable = pycg_names(precise)
    assert ("shop.checkout.checkout", "shop.cart.Cart.total") in edges
    assert "shop.cart.Cart.total" in nameable and "shop.checkout" in nameable


def test_the_index_report_says_what_changed_and_why(tmp_path: Path, git_repo) -> None:
    """`eval/precise_mode.py index`: the overlay's outcomes, its added edges by cause, and each new pair with the source
    line to check it against."""
    root, index = _repo(tmp_path, git_repo)
    report = run_index(argparse.Namespace(repo=root, frontend=None, scip=index, sample=5, seed=0))
    assert report["outcomes"]["added"] == 1 and report["calls_edges"]["added"] == 1
    assert report["added_by_cause"] == {"new pair FUNCTION -> METHOD, possible before": 1}
    (new,) = report["sample_of_new_pairs"]
    assert new["callee"].endswith("Cart.total:Method") and new["source"] == "return cart.total()"
    assert set(report["seconds"]) == {"graph", "read_index", "overlay"}
