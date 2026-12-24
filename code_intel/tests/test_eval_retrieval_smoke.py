"""Smoke test for eval/retrieval: query generation and metric plumbing on the shop fixture (not the numbers)."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.shop_fixture import build_shop_repo

pytestmark = pytest.mark.measuring

_EVAL_DIR = Path(__file__).resolve().parents[2] / "eval" / "retrieval"


def _load(name: str):
    if str(_EVAL_DIR) not in sys.path:
        sys.path.insert(0, str(_EVAL_DIR))
    spec = importlib.util.spec_from_file_location(name, _EVAL_DIR / f"{name}.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def shop(tmp_path):
    return build_shop_repo(tmp_path)


def test_query_sets_are_generated_from_the_index(shop):
    repo, index_dir, graph = shop
    queries = _load("queries")
    sets = queries.build_query_sets(index_dir, repo)

    assert set(sets) == {"exact", "scoped", "literal", "nonsense"}
    # exact-name gold always contains a symbol with that name
    for q, gold in zip(sets["exact"].queries, sets["exact"].gold):
        assert any(graph.get_node(g).name.lower() == q.lower() for g in gold)
    # literals are unique in-body strings whose gold is the innermost enclosing symbol
    lit = dict(zip(sets["literal"].queries, sets["literal"].gold))
    assert lit["cannot place an order for an empty cart"] == {"shop/orders.py:OrderService.place:Method"}
    assert lit["quantity must be a positive number of units"] == {"shop/cart.py:Cart.add_item:Method"}
    # scoped gold never contains test symbols
    assert not any(g.startswith("tests/") for gold in sets["scoped"].gold for g in gold)


def test_evaluate_reports_every_metric(shop):
    repo, index_dir, _ = shop
    queries = _load("queries")
    run = _load("run")
    sets = queries.build_query_sets(index_dir, repo)
    retrieve, _ = run.legacy_retriever(index_dir)

    result = run.evaluate(retrieve, sets)

    for name in ("exact", "literal", "scoped"):
        assert {"n", "hit@1", "recall@10", "mrr@10"} <= set(result[name])
        assert 0.0 <= result[name]["hit@1"] <= result[name]["recall@10"] <= 1.0
    assert "short_lists" in result["scoped"]
    assert result["nonsense"]["n"] == len(queries.NONSENSE)
    assert {"p50", "p95", "n"} <= set(result["latency_ms"])


def test_metrics_counts_hits_and_reciprocal_rank():
    run = _load("run")
    m = run._metrics([["a", "b"], ["x", "y", "b"], []], [{"a"}, {"b"}, {"z"}])
    assert m == {"n": 3, "hit@1": 0.333, "recall@10": 0.667, "mrr@10": round((1 + 1 / 3) / 3, 3)}


@pytest.mark.parametrize("index", ["", ".code-intel"], ids=["the default", "the state folder"])
@pytest.mark.parametrize("retriever", ["legacy", "engine"])
def test_run_reads_the_graph_that_its_usage_line_builds(tmp_path, monkeypatch, capsys, retriever, index):
    """A build puts its files into .code-intel/graphs/<revision>/, never into .code-intel itself. The build is the one that
    the usage names, typed in another folder than the repository, as the usage says."""
    repo, index_dir, _ = build_shop_repo(tmp_path / "source")
    shutil.rmtree(index_dir)  # the fixture's own index lies in the old place, where the old default found it
    who = ("-c", "user.name=t", "-c", "user.email=t@example.invalid")
    for words in (["init", "-q"], ["add", "."], [*who, "commit", "-qm", "x"]):
        subprocess.run(["git", *words], cwd=repo, check=True, capture_output=True)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    monkeypatch.chdir(checkout)
    run = _load("run")
    usage = re.search(r"after ``code-intel (build [^`]+)``", run.__doc__ or "")
    assert usage, run.__doc__
    built = CliRunner().invoke(cli, re.sub(r"\bR\b", str(repo), usage[1]).split())
    assert built.exit_code == 0, built.output
    more = ["--index", str(repo / index)] if index else []
    monkeypatch.setattr(sys, "argv", ["run.py", "--repo", str(repo), "--retriever", retriever, *more])
    run.main()
    assert "| exact" in capsys.readouterr().out
    assert not list(checkout.iterdir())  # nothing of the project's graph lands in the folder one stands in


def test_fetch_builds_each_project_at_every_call(tmp_path):
    """An index that is there already may come from another code-intel than the one that is measured."""
    builder = tmp_path / "bin" / "code-intel"
    builder.parent.mkdir()
    builder.write_text(f'#!/bin/sh\necho "$3" >> {tmp_path}/built\n')
    builder.chmod(0o755)
    for name in ("click", "rich", "django"):
        (tmp_path / "cache" / name / ".git").mkdir(parents=True)
        (tmp_path / "cache" / name / ".code-intel").mkdir()
    (tmp_path / "cache" / "click" / ".code-intel" / "bm25_index.json").write_text("{}")  # where old versions put it
    (tmp_path / "cache" / "rich" / ".code-intel" / "CURRENT").write_text("a revision\n")
    env = {**os.environ, "PATH": f"{builder.parent}:/usr/bin:/bin"}
    subprocess.run(["bash", str(_EVAL_DIR / "fetch_repos.sh"), str(tmp_path / "cache")], env=env, check=True, capture_output=True)
    assert [Path(line).name for line in (tmp_path / "built").read_text().split()] == ["click", "rich", "django"]
