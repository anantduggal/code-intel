"""``code-intel docs``: extractive module pages built from the graph, checked against the fixture's source."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.constants import NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.synthesis.module_docs import DocsOptions, generate_docs, is_test_path
from code_intel.tests.graph_fixture import build_python_graph, write_repo
from pipeline.symbol_table import SymbolTable

_EVAL_DIR = Path(__file__).resolve().parents[2] / "eval"

SHOP = {
    "shop/__init__.py": '"""Shop: carts, orders and checkout."""\n',
    "shop/cart.py": '''"""Shopping cart."""


class Cart:
    """Items a customer intends to buy."""

    def __init__(self):
        self.items = []

    def add(self, item):
        """Put an item in the cart."""
        self.items.append(item)
''',
    "shop/checkout.py": '''"""Turn a cart into a paid order."""
from shop.cart import Cart


def compute_total(cart):
    """Sum the prices of the items."""
    return sum(i["price"] for i in cart.items)


def checkout(cart):
    """Charge the customer for the cart."""
    total = compute_total(cart)
    return {"total": total}


def new_cart():
    """An empty cart."""
    return Cart()


def unused_helper():
    return 1
''',
    "shop/orders.py": '''"""Order services."""


class BaseService:
    """Runs a handler."""

    def run(self):
        return self.handle()

    def handle(self):
        return None


class OrderService(BaseService):
    """Places orders."""

    def handle(self):
        return "placed"
''',
    "payments/gateway.py": '''"""Card payments."""
from shop.checkout import compute_total


def charge(cart):
    """Charge the cart's total to a card."""
    return compute_total(cart)
''',
    "tests/test_checkout.py": '''from shop.checkout import checkout
from shop.orders import BaseService


def test_checkout():
    assert checkout(type("C", (), {"items": []})())["total"] == 0


def test_service():
    BaseService().run()
''',
}


def _commit_env(date: str, author: str = "Dana Shop") -> dict[str, str]:
    """A git environment that commits as ``author`` at ``date``, so page output does not depend on the clock."""
    return {**os.environ, "GIT_AUTHOR_NAME": author, "GIT_AUTHOR_EMAIL": "dev@example.com",
            "GIT_COMMITTER_NAME": author, "GIT_COMMITTER_EMAIL": "dev@example.com",
            "GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date}


def _commit(root: Path) -> None:
    subprocess.run(["git", "commit", "-q", "-m", "add the shop"], cwd=root, check=True, env=_commit_env("2026-01-02T03:04:05+00:00"))


def _git(root: Path, *args: str) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "Dana Shop", "GIT_AUTHOR_EMAIL": "dana@example.com",
           "GIT_COMMITTER_NAME": "Dana Shop", "GIT_COMMITTER_EMAIL": "dana@example.com",
           "GIT_AUTHOR_DATE": "2026-01-03T03:04:05+00:00", "GIT_COMMITTER_DATE": "2026-01-03T03:04:05+00:00"}
    return subprocess.run(["git", *args], cwd=root, check=True, env=env, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def shop(tmp_path: Path) -> tuple[Path, KnowledgeGraph]:
    root = tmp_path / "shop-repo"
    graph = build_python_graph(root, SHOP)
    _commit(root)
    return root, graph


def _facts_module():
    # eval/docs_facts.py is a script that imports its siblings by bare name (`jedi_calls`), as it does when run.
    # A real import (not exec from a file spec) registers it in sys.modules, which its dataclasses need.
    if str(_EVAL_DIR) not in sys.path:
        sys.path.insert(0, str(_EVAL_DIR))
    return importlib.import_module("docs_facts")


def test_pages_index_and_manifest(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    result = generate_docs(graph, root, out)
    pages = {p.page for p in result.pages}
    assert pages == {"index.md", "modules/shop.md", "modules/payments.md"}  # tests/ has no page by default
    assert (out / "docs.json").is_file()
    manifest = json.loads((out / "docs.json").read_text())
    assert manifest["generator"] == "code-intel docs" and manifest["commit"]
    index = (out / "index.md").read_text()
    assert "[shop](modules/shop.md)" in index and "[payments](modules/payments.md)" in index
    assert "## Module map" in index and "```mermaid" in index


def test_module_page_content(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    page = (out / "modules/shop.md").read_text()
    assert "> Shop: carts, orders and checkout." in page  # the package docstring is the purpose
    assert "— module docstring, `shop/__init__.py`" in page
    assert "| `checkout.py` |" in page and "Turn a cart into a paid order." in page
    assert "`compute_total` | `shop/checkout.py:5`" in page  # most-called, cited at its def line
    assert "## Call map" in page and "```mermaid" in page and '["checkout()"]' in page
    # tests (3): test_checkout -> checkout, test_service -> BaseService and -> BaseService.run (the call on the
    # constructed receiver ``BaseService().run()``, resolved since declared-type receivers)
    assert "**Called from:** `tests` (3), [payments](payments.md) (1)" in page
    assert "`unused_helper` (`shop/checkout.py:21`)" in page  # dead code, with path:line
    assert "`tests/test_checkout.py`" in page  # the test file that calls into the module
    assert "Dana Shop (1 commits, last 2026-01-02)" in page
    assert "add the shop" in page
    payments = (out / "modules/payments.md").read_text()
    assert "**Calls into:** [shop](shop.md) (1)" in payments
    assert "- `charge` (`payments/gateway.py:5`)" in payments  # no test reaches it


# An example folder as click ships them: a README, and code with no docstring.
README_EXAMPLE = {
    "examples/demo/demo.py": "def main():\n    return 1\n",
    "examples/demo/README": "$ demo_\n\n  demo is a small example that shows how a\n  command reads its options.\n\n"
    "Usage:\n\n  $ demo --help\n",
}


def test_a_folder_without_a_docstring_takes_its_purpose_from_its_readme(tmp_path):
    root = tmp_path / "shop-repo"
    graph = build_python_graph(root, {**SHOP, **README_EXAMPLE})
    _commit(root)
    result = generate_docs(graph, root, tmp_path / "docs")
    page = (tmp_path / "docs/modules/examples/demo.md").read_text()
    assert "> demo is a small example that shows how a command reads its options." in page
    assert "— README, `examples/demo/README`" in page
    fact = next(f for p in result.pages if p.module == "examples/demo" for f in p.facts if f["t"] == "doc")
    facts = _facts_module()
    assert facts.check_doc(fact, facts.Checkout(root)) == (True, "")


def test_a_docstring_comes_before_the_readme(tmp_path):
    root = tmp_path / "shop-repo"
    graph = build_python_graph(root, {**SHOP, "shop/README.md": "# Shop\n\nThis README describes the shop in other words.\n"})
    _commit(root)
    generate_docs(graph, root, tmp_path / "docs")
    page = (tmp_path / "docs/modules/shop.md").read_text()
    assert "> Shop: carts, orders and checkout." in page
    assert "in other words" not in page


@pytest.mark.parametrize(
    ("text", "paragraph"),
    [
        ("# Shop\n\n[![build](b.svg)](ci)\n\nA tool that turns carts into orders.\n", "A tool that turns carts into orders."),
        ("Shop\n====\n\n.. note:: read me\n\nIts second   line\nwraps here, and is prose.\n", "Its second line wraps here, and is prose."),
        ("```\nshop --help\n```\n\n    an indented code block, long enough\n\nUsage:\n", ""),
    ],
    ids=["after-a-heading-and-a-badge", "after-an-rst-title-and-a-directive", "no-prose"],
)
def test_a_readme_is_quoted_from_its_first_prose_paragraph(text, paragraph):
    from code_intel.synthesis.module_docs import _readme_paragraph

    assert _readme_paragraph(text) == paragraph


def test_test_reach_follows_calls_classes_and_overrides(shop, tmp_path):
    from code_intel.synthesis.module_docs import _Index, _Sources

    root, graph = shop
    idx = _Index(graph, _Sources(root, None))
    reached = {graph.get_node(n).name for n in idx.reached_by_tests if graph.get_node(n)}
    assert {"checkout", "compute_total"} <= reached  # resolved calls
    assert "run" in reached and "handle" in reached  # methods of a class the test builds
    override = "shop/orders.py:OrderService.handle:Method"
    assert override in idx.reached_by_tests  # BaseService.handle reached -> the override is too
    assert "charge" not in reached and "new_cart" not in reached


def test_every_cited_line_matches_the_source(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    result = generate_docs(graph, root, out)
    facts = _facts_module()
    src = facts.Checkout(root)
    syms = [f for p in result.pages for f in p.facts if f["t"] == "sym"]
    assert syms
    for f in syms:
        ok, why = facts.check_sym(f, src)
        assert ok, (f, why)
    docs = [f for p in result.pages for f in p.facts if f["t"] == "doc"]
    assert docs and all(facts.check_doc(f, src)[0] for f in docs)


def test_the_symbol_grader_finds_a_typescript_definition_behind_its_modifiers(tmp_path):
    lines = {
        "Box": "export abstract class Box {",
        "fromError": "  static fromError = (error: Error) => ({ error });",
        "again": "  protected override readonly again: () => void = () => this.gone();",
        "area": "  abstract area(): number;",
        "size": "  get size() { return 1; }",
        "steps": "  static async *steps() { yield 1; }",
    }
    write_repo(tmp_path, {"box.ts": "\n".join([*lines.values(), "}"]) + "\n"})
    facts = _facts_module()
    src = facts.Checkout(tmp_path)
    found = {name: facts.check_sym({"path": "box.ts", "line": at, "name": name}, src)[0] for at, name in enumerate(lines, 1)}
    assert found == dict.fromkeys(lines, True)
    assert not facts.check_sym({"path": "box.ts", "line": 1, "name": "gone"}, src)[0]  # called there, not defined


def test_output_is_deterministic_and_stale_pages_are_removed(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    first = {p: (out / p).read_bytes() for p in ("index.md", "modules/shop.md", "docs.json")}
    generate_docs(graph, root, out)
    assert first == {p: (out / p).read_bytes() for p in first}
    (out / "notes.md").write_text("mine")  # not ours: never touched
    result = generate_docs(graph, root, out, DocsOptions(only=("shop",)))
    assert result.removed == ["modules/payments.md"]
    assert not (out / "modules/payments.md").exists() and (out / "notes.md").read_text() == "mine"


def test_only_a_page_that_a_run_wrote_is_deleted_whatever_docs_json_names(shop, tmp_path):
    """``docs.json`` is a file of the repository: it can name anything."""
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    ours = (out / "modules/payments.md").read_text()
    mine = {"notes.md": ours, "docs/other.md": ours, "docs/modules/by-hand.md": "# By hand\n", "docs/modules/kept.txt": ours}
    for name, text in mine.items():
        (tmp_path / name).write_text(text)
    (out / "modules/away").symlink_to(tmp_path, target_is_directory=True)
    (out / "modules/link.md").symlink_to(tmp_path / "notes.md")
    names = ["../notes.md", str(tmp_path / "notes.md"), "modules/../../notes.md", "modules/away/notes.md", "modules/link.md"]
    names += ["other.md", "modules/by-hand.md", "modules/kept.txt", "modules/payments.md", "modules/\0.md", "modules/\ud800.md"]
    data = json.loads((out / "docs.json").read_text())
    (out / "docs.json").write_text(json.dumps(data | {"pages": [{"page": name} for name in names]}))
    assert generate_docs(graph, root, out, DocsOptions(only=("shop",))).removed == ["modules/payments.md"]
    assert not (out / "modules/payments.md").exists() and (out / "modules/link.md").is_symlink()
    assert {name: (tmp_path / name).read_text() for name in mine} == mine


@pytest.mark.parametrize("pages", ["[]", '{"pages": [{"page": ["a list"]}, {"page": null}, 1]}', '{"pages": 1}'])
def test_a_docs_json_of_another_form_is_written_anew(shop, tmp_path, pages):
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    first = (out / "docs.json").read_text()
    (out / "docs.json").write_text(pages)
    assert generate_docs(graph, root, out).removed == [] and (out / "docs.json").read_text() == first


def test_no_page_is_written_through_a_link(shop, tmp_path):
    root, graph = shop
    out, away = tmp_path / "docs", tmp_path / "away"
    generate_docs(graph, root, out)
    away.mkdir()
    (away / "mine.md").write_text("mine")
    for name in ("index.md", "index.md.tmp", "docs.json.tmp", "modules/shop.md", "modules/shop.md.tmp"):
        (out / name).unlink(missing_ok=True)
        (out / name).symlink_to(away / "mine.md")
    generate_docs(graph, root, out)
    assert (away / "mine.md").read_text() == "mine" and not (out / "modules/shop.md").is_symlink()
    shutil.rmtree(out / "modules")
    (out / "modules").symlink_to(away, target_is_directory=True)
    with pytest.raises(ValueError, match="modules"):
        generate_docs(graph, root, out)
    assert [p.name for p in away.iterdir()] == ["mine.md"]


@pytest.mark.parametrize("name", ["docs.json", "index.md", "modules/shop.md"])
def test_a_link_to_what_is_no_file_is_replaced_and_not_read(shop, tmp_path, name):
    """A folder here; the same line keeps a run from waiting for ever at a pipe."""
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    first = (out / name).read_text()
    (out / name).unlink()
    (out / name).symlink_to(tmp_path, target_is_directory=True)
    generate_docs(graph, root, out)
    assert not (out / name).is_symlink() and (out / name).read_text() == first


def test_the_docs_folder_of_a_repository_does_not_lead_out_of_it(shop, tmp_path):
    root, graph = shop
    db = root / ".code-intel" / "graph.db"
    db.parent.mkdir(parents=True)
    KnowledgeGraph.serialize(graph, SymbolTable(), db.parent / "graph.pickle")
    away = tmp_path / "away"
    away.mkdir()
    (root / "docs").mkdir(exist_ok=True)
    (root / "docs/code-intel").symlink_to(away, target_is_directory=True)
    res = CliRunner().invoke(cli, ["docs", "--repo", str(root)])
    assert res.exit_code == 1 and "leads out of the repository" in res.output and not list(away.iterdir())
    (root / "pages").symlink_to(away, target_is_directory=True)
    beside = CliRunner().invoke(cli, ["docs", "--repo", str(root), "--out", "pages/../new"])
    assert beside.exit_code == 1 and str(tmp_path / "new") in beside.output and not (tmp_path / "new").exists()
    named = CliRunner().invoke(cli, ["docs", "--repo", str(root), "--out", str(away)])  # the user says so
    assert named.exit_code == 0 and (away / "index.md").is_file()


def test_include_tests_and_no_git(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    result = generate_docs(graph, root, out, DocsOptions(include_tests=True, git=False))
    assert "modules/tests.md" in {p.page for p in result.pages}
    assert "Owners and recent changes" not in (out / "modules/shop.md").read_text()


def test_is_test_path():
    assert is_test_path("tests/test_x.py") and is_test_path("pkg/test_x.py") and is_test_path("a/b_test.go")
    assert is_test_path("web/src/app.spec.ts") and is_test_path("web/__tests__/x.js")
    assert not is_test_path("django/test/client.py")  # a library's test utilities are source


def test_cli_docs_json_and_missing_graph(shop, tmp_path):
    root, graph = shop
    db = tmp_path / "by-hand" / "graph.db"  # in the project's own folder it would be built again, from the files
    db.parent.mkdir(parents=True)
    KnowledgeGraph.serialize(graph, SymbolTable(), db.parent / "graph.pickle")
    out = tmp_path / "cli-docs"
    res = CliRunner().invoke(cli, ["docs", "--repo", str(root), "--db", str(db), "--out", str(out), "--json"])
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert [p["page"] for p in data["pages"]][:1] == ["index.md"]
    assert (out / "modules" / "shop.md").is_file()

    missing = CliRunner().invoke(cli, ["docs", "--repo", str(tmp_path / "nowhere")])
    assert missing.exit_code == 1
    assert "Next: build it first: code-intel build" in missing.output


def test_dry_run_writes_nothing_and_reports_each_change(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    dry = generate_docs(graph, root, out, DocsOptions(dry_run=True))
    assert dry.dry_run and not out.exists()
    assert dry.added == ["index.md", "modules/payments.md", "modules/shop.md"] and not dry.changed and not dry.removed
    generate_docs(graph, root, out)
    assert not generate_docs(graph, root, out, DocsOptions(dry_run=True)).stale
    (out / "modules" / "shop.md").write_text("edited by hand\n")
    drift = generate_docs(graph, root, out, DocsOptions(dry_run=True, only=("shop",)))
    # the index lists the modules, so narrowing to shop/ changes it too
    assert drift.changed == ["index.md", "modules/shop.md"] and drift.removed == ["modules/payments.md"] and not drift.added
    assert (out / "modules" / "shop.md").read_text() == "edited by hand\n"  # dry run: untouched
    assert (out / "modules" / "payments.md").is_file()


def test_manifest_keeps_its_commit_while_no_page_changes(shop, tmp_path):
    """A merge that changes no page must leave docs.json byte-identical, or a commit-on-diff CI job commits on
    every merge (decisions/0008)."""
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    manifest = json.loads((out / "docs.json").read_text())
    head = manifest["commit"]
    manifest["commit"] = "0" * 40  # as if the pages were last regenerated at an earlier commit
    (out / "docs.json").write_text(json.dumps(manifest, indent=1) + "\n")
    before = (out / "docs.json").read_bytes()
    result = generate_docs(graph, root, out)
    assert not result.stale and (out / "docs.json").read_bytes() == before
    (out / "modules" / "shop.md").write_text("stale\n")
    result = generate_docs(graph, root, out)
    assert result.changed == ["modules/shop.md"]
    assert json.loads((out / "docs.json").read_text())["commit"] == head


def test_a_commit_that_changes_no_page_changes_no_file(shop, tmp_path):
    """HEAD moves on every merge. If the index stamped HEAD, every merge would change index.md, and a job that
    commits the docs would open a pull request after each merge, the merge of its own docs commit included."""
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    before = {p.relative_to(out): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()}
    (root / "NOTES.txt").write_text("not code\n")
    _git(root, "add", "NOTES.txt")
    _git(root, "commit", "-q", "-m", "notes")
    result = generate_docs(graph, root, out)
    assert not result.stale, (result.changed, result.added, result.removed)
    assert {p.relative_to(out): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()} == before
    dry = generate_docs(graph, root, out, DocsOptions(dry_run=True))  # what --check runs
    assert not dry.stale and not dry.changed

    # docs.json's facts differ from the pages' (an older generator wrote it) while no page text does: the manifest is
    # rewritten, and it keeps naming the commit the index names.
    first = json.loads((out / "docs.json").read_text())["commit"]
    manifest = json.loads((out / "docs.json").read_text())
    manifest["pages"][0]["facts"] = []
    (out / "docs.json").write_text(json.dumps(manifest, indent=1) + "\n")
    generate_docs(graph, root, out)
    assert json.loads((out / "docs.json").read_text())["commit"] == first
    assert f"at commit `{first[:12]}`" in (out / "index.md").read_text()

    (out / "modules" / "shop.md").write_text("stale\n")
    generate_docs(graph, root, out)  # a page changes: the stamp moves to the commit the pages now come from
    head = _git(root, "rev-parse", "HEAD")
    assert f"at commit `{head[:12]}`" in (out / "index.md").read_text()
    assert json.loads((out / "docs.json").read_text())["commit"] == head


def test_removing_a_module_moves_the_stamp_and_the_manifest_together(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    first = _git(root, "rev-parse", "HEAD")
    _git(root, "rm", "-q", "-r", "payments")
    smaller = build_python_graph(root, {k: v for k, v in SHOP.items() if not k.startswith("payments/")})
    _git(root, "commit", "-q", "-m", "drop payments")
    head = _git(root, "rev-parse", "HEAD")
    result = generate_docs(smaller, root, out)
    assert result.removed == ["modules/payments.md"] and not (out / "modules" / "payments.md").exists()
    assert f"at commit `{head[:12]}`" in (out / "index.md").read_text()
    assert json.loads((out / "docs.json").read_text())["commit"] == head != first


def test_cli_check_exits_1_only_when_stale(shop, tmp_path):
    root, graph = shop
    db = root / ".code-intel" / "graph.db"
    db.parent.mkdir(parents=True)
    KnowledgeGraph.serialize(graph, SymbolTable(), db.parent / "graph.pickle")
    out = tmp_path / "cli-docs"
    stale = CliRunner().invoke(cli, ["docs", "--repo", str(root), "--out", str(out), "--check"])
    assert stale.exit_code == 1 and "3 would be added" in stale.output and not out.exists()
    assert "Next: code-intel docs" in stale.output
    assert CliRunner().invoke(cli, ["docs", "--repo", str(root), "--out", str(out)]).exit_code == 0
    fresh = CliRunner().invoke(cli, ["docs", "--repo", str(root), "--out", str(out), "--check", "--json"])
    assert fresh.exit_code == 0
    data = json.loads(fresh.output)
    assert data["dry_run"] and data["unchanged"] == 3 and not (data["added"] or data["changed"] or data["removed"])


def test_symbols_whose_calls_are_not_traced_make_no_call_claims(shop, tmp_path):
    """A plug-in below L3 marks its symbols calls_traced=False (decisions/0006): they have no CALLS edges, so a page
    must not list them as untested or count them in test reach."""
    root, graph = shop
    for n in graph.iter_nodes():
        if n.file_path == "payments/gateway.py" and n.kind != NodeKind.FILE:
            n.metadata = {**(n.metadata or {}), "calls_traced": False, "language": "cobol"}
    out = tmp_path / "docs"
    generate_docs(graph, root, out, DocsOptions(git=False))
    page = (out / "modules" / "payments.md").read_text()
    assert "Calls are not traced for cobol yet" in page
    assert "Public callables no test reaches" not in page
    assert "reached from tests" not in page and "## Dead code" not in page
    assert "`charge`" in page  # still listed in the API


def _bump_facts(out: Path, page: str) -> None:
    """Make the previous run's facts for *page* differ, as a code change would."""
    manifest = json.loads((out / "docs.json").read_text())
    for entry in manifest["pages"]:
        if entry["page"] == page:
            entry["facts"] = [*entry["facts"], {"t": "count", "key": "changed", "module": "shop", "value": 1}]
    (out / "docs.json").write_text(json.dumps(manifest, indent=1) + "\n")


def test_summaries_are_kept_until_the_facts_change(shop, tmp_path):
    """The rule agreed for the docs CI: an LLM summary is asked for only when a page's facts changed, a keyless run keeps it (marked
    stale if the facts moved), and a failing summarizer never blocks a page."""
    root, graph = shop
    out = tmp_path / "docs"
    asked: list[str] = []

    def first(pf):
        asked.append(pf.page)
        assert pf.facts and pf.text.startswith(f"# {pf.module}")
        return f"{pf.module} summary one."

    generate_docs(graph, root, out, summarizer=first)
    page = (out / "modules" / "shop.md").read_text()
    assert page.startswith("# shop\n\n<!-- summary:start -->") and "shop summary one." in page
    assert sorted(asked) == ["modules/payments.md", "modules/shop.md"]  # module pages only, not the index

    # same facts: the summary is kept byte for byte, the summarizer is not asked again
    asked.clear()
    assert not generate_docs(graph, root, out, summarizer=lambda pf: asked.append(pf.page) or "other").stale
    assert asked == [] and (out / "modules" / "shop.md").read_text() == page

    # facts changed and no summarizer (a keyless CI run): keep the summary, mark it stale, never delete it
    _bump_facts(out, "modules/shop.md")
    generate_docs(graph, root, out)
    stale = (out / "modules" / "shop.md").read_text()
    assert "shop summary one." in stale and "Possibly stale" in stale
    assert "Possibly stale" not in (out / "modules" / "payments.md").read_text()

    # a failing summarizer: the page is still written and keeps what it had
    _bump_facts(out, "modules/shop.md")

    def broken(pf):
        raise RuntimeError("rate limited")

    generate_docs(graph, root, out, summarizer=broken)
    assert "shop summary one." in (out / "modules" / "shop.md").read_text()

    # facts changed with a working summarizer: a fresh summary, the stale mark gone
    _bump_facts(out, "modules/shop.md")
    generate_docs(graph, root, out, summarizer=lambda pf: "shop summary two.")
    fresh = (out / "modules" / "shop.md").read_text()
    assert "shop summary two." in fresh and "summary one" not in fresh and "Possibly stale" not in fresh
    assert fresh.count("<!-- summary:start -->") == 1


def test_a_summary_does_not_disturb_the_checked_facts(shop, tmp_path):
    root, graph = shop
    out = tmp_path / "docs"
    generate_docs(graph, root, out, summarizer=lambda pf: "Prose that is not a fact.")
    facts = _facts_module()
    manifest = json.loads((out / "docs.json").read_text())
    syms = [f for p in manifest["pages"] for f in p["facts"] if f["t"] == "sym"]
    src = facts.Checkout(root)
    assert syms and all(facts.check_sym(f, src)[0] for f in syms)
    assert all("Prose that is not a fact" not in str(f) for p in manifest["pages"] for f in p["facts"])


def _commit_change(root: Path, path: str, message: str, date: str, author: str = "Dana Shop") -> None:
    """Append a line to ``path`` (created when missing) and commit it with ``message`` at ``date``."""
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    old = target.read_text(encoding="utf-8") if target.exists() else ""
    target.write_text(old + f"# {date}\n", encoding="utf-8")
    env = _commit_env(date, author)
    subprocess.run(["git", "add", path], cwd=root, check=True, env=env)
    subprocess.run(["git", "commit", "-q", "-m", message], cwd=root, check=True, env=env)


@pytest.fixture
def rounded_history(shop, tmp_path):
    """The shop fixture after a reasoned fix (PR #34, issue #12) and a formatting pass: its page and its docs.json."""
    root, graph = shop
    _commit_change(root, "shop/cart.py",
                   "fix(cart): totals round half up (#34)\n\nTotals now round half up because the old rounding "
                   "over-charged some carts by a cent. Fixes #12.", "2026-02-01T10:00:00+00:00")
    _commit_change(root, "shop/cart.py", "style: reformat the cart", "2026-02-02T10:00:00+00:00")
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    return (out / "modules/shop.md").read_text(), json.loads((out / "docs.json").read_text())


def test_a_change_row_gives_its_pr_its_issues_and_the_reason_its_message_states(rounded_history):
    page, _ = rounded_history
    row = next(line for line in page.splitlines() if "totals round half up" in line)
    assert "PR #34" in row
    assert "#12" in row
    assert "over-charged some carts by a cent" in row


def test_mechanical_commits_are_left_out_of_the_history(rounded_history):
    page, _ = rounded_history
    assert "reformat the cart" not in page  # folded, as `code-intel why` folds it


def test_a_full_history_names_the_commit_that_introduced_the_module(rounded_history):
    page, _ = rounded_history
    introduced = next(line for line in page.splitlines() if line.startswith("Introduced in"))
    assert "add the shop" in introduced


def test_each_cited_commit_is_a_history_fact_with_its_role_and_full_sha(rounded_history):
    _, manifest = rounded_history
    cited = [f for p in manifest["pages"] if p["page"] == "modules/shop.md" for f in p["facts"] if f["t"] == "history"]
    assert sorted({f["role"] for f in cited}) == ["changed", "introduced"]
    assert {len(f["sha"]) for f in cited} == {40}


def test_a_commit_elsewhere_leaves_a_module_history_unchanged(shop, tmp_path):
    """The section depends only on the commits that touched the module (decisions/0013), owners included."""
    root, graph = shop
    _commit_change(root, "shop/cart.py", "fix(cart): keep the cart sorted", "2026-02-01T10:00:00+00:00", "Ana Cart")
    _commit_change(root, "shop/orders.py", "feat(orders): order notes", "2026-03-01T10:00:00+00:00", "Ben Orders")
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    before = (out / "modules/shop.md").read_bytes()
    _commit_change(root, "payments/gateway.py", "feat(payments): retries", "2027-09-01T10:00:00+00:00", "Cy Pay")
    generate_docs(graph, root, out)
    assert (out / "modules/shop.md").read_bytes() == before


def test_history_without_a_full_read_does_not_claim_an_introducing_commit(shop, tmp_path):
    root, graph = shop
    _commit_change(root, "shop/cart.py", "fix(cart): keep the cart sorted", "2026-02-01T10:00:00+00:00")
    out = tmp_path / "docs"
    generate_docs(graph, root, out, DocsOptions(max_commits=1))  # the oldest commit read is not the first one
    page = (out / "modules/shop.md").read_text()
    assert "Owners and recent changes" in page and "Introduced in" not in page


def _docs_output(out: Path) -> dict[str, bytes]:
    """Every file ``code-intel docs`` wrote, by path: what a commit outside the documented code must leave alone,
    the index's commit stamp and docs.json included."""
    return {str(p.relative_to(out)): p.read_bytes() for p in sorted(out.rglob("*")) if p.is_file()}


@pytest.mark.parametrize(
    "path",
    ["NOTES.txt", "docs/code-intel/index.md", "shop/tests/test_cart.py"],
    ids=["a notes file", "the committed docs", "an undocumented sub-folder"],
)
def test_a_commit_outside_the_documented_code_does_not_slide_a_full_history_window(shop, tmp_path, path):
    """The window (``max_commits``) counts only commits that touch documented code. A commit elsewhere, the merge of
    a committed-docs pull request included, would otherwise push the oldest commit out and change the pages."""
    root, graph = shop
    _commit_change(root, "shop/cart.py", "fix(cart): keep the cart sorted", "2026-02-01T10:00:00+00:00")
    out, opts = tmp_path / "docs", DocsOptions(max_commits=1)
    generate_docs(graph, root, out, opts)
    before = _docs_output(out)
    _commit_change(root, path, "chore: notes", "2026-03-01T10:00:00+00:00")
    generate_docs(graph, root, out, opts)
    assert _docs_output(out) == before


def test_a_frontend_repository_counts_only_its_own_commits_to_documented_code(tmp_path):
    """A repository mounted with ``--frontend`` has its own history and its own window, read from its own root."""
    root, web = tmp_path / "shop-repo", tmp_path / "web-repo"
    app = '"""Storefront pages."""\n\n\ndef home():\n    """The landing page."""\n    return "home"\n'
    graph = build_python_graph(root, {**SHOP, "frontend/web/app.py": app})
    _commit(root)
    write_repo(web, {"web/app.py": app})
    _commit(web)
    _commit_change(web, "web/app.py", "feat(web): show the cart count", "2026-02-01T10:00:00+00:00")
    _commit_change(web, "README.md", "docs: how to run the storefront", "2026-03-01T10:00:00+00:00")
    out = tmp_path / "docs"
    generate_docs(graph, root, out, DocsOptions(max_commits=1, frontend_root=web))
    page = next(p for p in json.loads((out / "docs.json").read_text())["pages"] if p["module"] == "frontend/web")
    assert "show the cart count" in (out / page["page"]).read_text()


def test_the_history_is_read_for_each_folder_and_extension_and_names_odd_files_literally():
    from code_intel.synthesis.module_docs import _pathspecs

    specs = _pathspecs(["shop/cart.py", "shop/models.py", "Makefile", "odd[1].py", "setup.py"])
    assert specs == [":(glob)*.py", ":(glob)shop/*.py", ":(literal)Makefile", ":(literal)odd[1].py"]


def test_a_quoted_reason_keeps_its_angle_brackets(shop, tmp_path):
    """A reason is free text from a commit message: "List<str>" must not render as an HTML tag and vanish."""
    root, graph = shop
    _commit_change(root, "shop/cart.py", "fix(cart): typed lines\n\nLines are a List<str> because the receipt "
                   "printer reads plain text.", "2026-02-01T10:00:00+00:00")
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    row = next(line for line in (out / "modules/shop.md").read_text().splitlines() if "typed lines" in line)
    assert "List&lt;str>" in row and "<str>" not in row


def test_a_change_merged_through_a_pull_request_shows_that_pr(shop, tmp_path):
    """A commit that came in through a "Merge pull request #N" merge gets that PR, by the `why` tool's own rule."""
    root, graph = shop
    env = _commit_env("2026-02-03T10:00:00+00:00")
    main = subprocess.run(["git", "symbolic-ref", "--short", "HEAD"], cwd=root, capture_output=True, text=True,
                          check=True).stdout.strip()
    subprocess.run(["git", "checkout", "-q", "-b", "order-notes"], cwd=root, check=True, env=env)
    _commit_change(root, "shop/orders.py", "feat(orders): order notes", "2026-02-02T10:00:00+00:00")
    subprocess.run(["git", "checkout", "-q", main], cwd=root, check=True, env=env)
    subprocess.run(["git", "merge", "-q", "--no-ff", "-m", "Merge pull request #7 from dana/order-notes",
                    "order-notes"], cwd=root, check=True, env=env)
    out = tmp_path / "docs"
    generate_docs(graph, root, out)
    row = next(line for line in (out / "modules/shop.md").read_text().splitlines() if "order notes" in line)
    assert "PR #7" in row
    facts = json.loads((out / "docs.json").read_text())
    cited = {f["sha"][:7]: f["pr"] for p in facts["pages"] for f in p["facts"] if f["t"] == "history"}
    assert 7 in cited.values() and None in cited.values()  # the first commit was committed directly


def test_the_file_count_grader_counts_the_files_a_build_of_the_checkout_indexes(shop, tmp_path):
    """A build of the checkout (as the docs CI runs it) parses its JavaScript too, at its real paths, and walks no
    ``.pyi`` stubs, ``.d.ts`` declarations or minified bundles: a script beside the shop's Python is a file of its page,
    a stub, a declaration and a bundle are not, and the grader counts the same files."""
    from code_intel.freshness.revisions import resolve_graph
    from code_intel.synthesis.module_docs import load_graph

    root, _ = shop
    (root / "shop/replay.mjs").write_text("export const replay = () => 1;\n")
    (root / "shop/cart.pyi").write_text("class Cart: ...\n")
    (root / "shop/replay.d.ts").write_text("export declare const replay: () => number;\n")
    (root / "shop/index-Z2AbOzqN.js").write_text("!function(){" + ";".join(f"var a{i}=function(b){{return b+{i}}}" for i in range(80)) + "}();\n")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "a replay script, its declaration, a stub and a bundle")
    db = tmp_path / "built" / "graph.db"
    built = CliRunner().invoke(cli, ["build", "--repo", str(root), "--db", str(db)])
    assert built.exit_code == 0, built.output
    page = next(p for p in generate_docs(load_graph(resolve_graph(db)), root, tmp_path / "docs").pages if p.module == "shop")
    claimed = next(f["value"] for f in page.facts if f["t"] == "count" and f["key"] == "files")
    folders = _facts_module().tracked_source_files(root)
    assert len(folders["shop"]) == claimed
    assert "shop/replay.mjs" in folders["shop"]
    assert not any(f.endswith((".pyi", ".d.ts", "Z2AbOzqN.js")) for f in folders["shop"])


@pytest.fixture
def graded_history(shop, tmp_path):
    """The grader, the shop checkout's folders, and the history facts the shop page cites after a reasoned fix."""
    root, graph = shop
    _commit_change(root, "shop/cart.py", "fix(cart): keep line order\n\nLines keep their order because receipts "
                   "list items as they were added.", "2026-02-01T10:00:00+00:00")
    result = generate_docs(graph, root, tmp_path / "docs")
    facts = _facts_module()
    cited = [f for p in result.pages for f in p.facts if f["t"] == "history" and f["module"] == "shop"]
    return facts, root, facts.tracked_source_files(root), cited


def test_the_history_grader_accepts_every_commit_the_pages_cite(graded_history):
    """eval/docs_facts.py grades history facts from git itself."""
    facts, root, folders, cited = graded_history
    assert cited
    assert [why for f in cited for ok, why in [facts.check_commit(f, root, folders)] if not ok] == []


@pytest.mark.parametrize("wrong", [
    pytest.param({"sha": "0" * 40}, id="an unknown commit"),
    pytest.param({"reason": "because totals were wrong"}, id="a misquoted reason"),
    pytest.param({"role": "introduced"}, id="a false first commit"),  # "add the shop" came first
    pytest.param({"module": "payments"}, id="the wrong folder"),
])
def test_the_history_grader_rejects_a_wrong_claim(graded_history, wrong):
    """A claim the page did not earn fails rather than passing."""
    facts, root, folders, cited = graded_history
    changed = next(f for f in cited if f["role"] == "changed" and f["reason"])
    assert not facts.check_commit({**changed, **wrong}, root, folders)[0]
