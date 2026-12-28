"""eval/docs_facts.py: the grader of the docs pages accepts what a page earned and nothing else."""

from __future__ import annotations

import json

import pytest

from code_intel.freshness.revisions import resolve_graph
from code_intel.synthesis.module_docs import generate_docs
from code_intel.tests import test_module_docs
from code_intel.tests.test_docs_site import _docs_gen
from code_intel.tests.test_module_docs import _commit_change, _facts_module, _git

pytestmark = pytest.mark.measuring

checkout = test_module_docs.shop  # the fixture


def test_the_file_count_grader_counts_the_files_a_build_of_the_checkout_indexes(checkout, tmp_path, monkeypatch):
    """A build of the checkout (as the docs CI runs it) parses its JavaScript too, at its real paths, and walks no
    ``.pyi`` stubs, ``.d.ts`` declarations or minified bundles: a script beside the shop's Python is a file of its page,
    a stub, a declaration and a bundle are not, and the grader counts the same files."""
    root, _ = checkout
    (root / "shop/replay.mjs").write_text("export const replay = () => 1;\n")
    (root / "shop/cart.pyi").write_text("class Cart: ...\n")
    (root / "shop/replay.d.ts").write_text("export declare const replay: () => number;\n")
    (root / "shop/index-Z2AbOzqN.js").write_text(
        "!function(){" + ";".join(f"var a{i}=function(b){{return b+{i}}}" for i in range(80)) + "}();\n"
    )
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "a replay script, its declaration, a stub and a bundle")
    db = tmp_path / "built" / "graph.db"
    gen = _docs_gen()
    monkeypatch.setattr(gen, "ROOT", root)
    docs = tmp_path / "docs"
    gen.code_map(docs, db=db)
    assert resolve_graph(db).is_file()
    manifest = json.loads((docs / "docs.json").read_text(encoding="utf-8"))
    page = next(p for p in manifest["pages"] if p["page"] == "modules/shop.md")
    claimed = next(f["value"] for f in page["facts"] if f["t"] == "count" and f["key"] == "files")
    folders = _facts_module().tracked_source_files(root)
    assert len(folders["shop"]) == claimed
    assert "shop/replay.mjs" in folders["shop"]
    assert not any(f.endswith((".pyi", ".d.ts", "Z2AbOzqN.js")) for f in folders["shop"])


@pytest.fixture
def graded_history(checkout, tmp_path):
    """The grader, the shop checkout's folders, and the history facts the shop page cites after a reasoned fix."""
    root, graph = checkout
    _commit_change(
        root,
        "shop/cart.py",
        "fix(cart): keep line order\n\nLines keep their order because receipts list items as they were added.",
        "2026-02-01T10:00:00+00:00",
    )
    result = generate_docs(graph, root, tmp_path / "docs")
    facts = _facts_module()
    cited = [f for p in result.pages for f in p.facts if f["t"] == "history" and f["module"] == "shop"]
    return facts, root, facts.tracked_source_files(root), cited


def test_the_history_grader_accepts_every_commit_the_pages_cite(graded_history):
    """eval/docs_facts.py grades history facts from git itself."""
    facts, root, folders, cited = graded_history
    assert cited
    assert [why for f in cited for ok, why in [facts.check_commit(f, root, folders)] if not ok] == []


@pytest.mark.parametrize(
    "wrong",
    [
        pytest.param({"sha": "0" * 40}, id="an unknown commit"),
        pytest.param({"reason": "because totals were wrong"}, id="a misquoted reason"),
        pytest.param({"role": "introduced"}, id="a false first commit"),  # "add the shop" came first
        pytest.param({"module": "payments"}, id="the wrong folder"),
    ],
)
def test_the_history_grader_rejects_a_wrong_claim(graded_history, wrong):
    """A claim the page did not earn fails rather than passing."""
    facts, root, folders, cited = graded_history
    changed = next(f for f in cited if f["role"] == "changed" and f["reason"])
    assert not facts.check_commit({**changed, **wrong}, root, folders)[0]


def test_the_symbol_grader_finds_a_function_by_the_call_that_gets_it(tmp_path):
    (tmp_path / "app.ts").write_text('app.get(\n  "/x",\n  (c) => load(c),\n)\nconst a = 1\n')
    facts = _facts_module()
    fact = {"path": "app.ts", "name": 'app.get("/x")', "line": 3}
    assert facts.check_sym(fact, facts.Checkout(tmp_path))[0]
    assert not facts.check_sym(fact | {"name": 'app.post("/x")'}, facts.Checkout(tmp_path))[0]
