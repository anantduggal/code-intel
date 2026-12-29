"""Incremental == full differential harness (shared by tests and eval scripts).

A scripted shop-domain repository with one commit per edit class. For every
commit the harness runs an incremental build (chained from the previous
commit's state) and a fresh full build of the same commit, then compares
Layer-1 structure (see ``pipeline.invariants``).

Edit classes, each a known way an incremental build can drift:
  add_module      an unchanged file imports a module that only now exists
  ambiguity       a second same-name def makes an unimported (fuzzy) call ambiguous
  cascade         a base-class/type file changes; dependents must keep EXTENDS/USES_TYPE
  delete          a file is deleted
  rename          a file moves to a new folder
  comment_only    comments shift line numbers in a file
  co_change_N     two files change together three times (git co-change coupling)
  coupled_cascade a file both coupled files import changes: they become cascade files
  same_name_classes, same_name_classes_resolved_again
                  a file whose tests each define a class of one name comes in; unchanged, it is resolved again
  external_type_* an annotation names a type defined nowhere in the repo, then it goes away
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from click.testing import CliRunner

from code_intel.constants import EdgeType
from code_intel.freshness.revisions import CURRENT_FILE, GRAPHS_DIR, RevisionStore, resolve_graph, state_of
from code_intel.graph import KnowledgeGraph
from code_intel.graph_diff import load_graph
from pipeline.invariants import Layer1Diff, Violation, check_invariants, diff_layer1, strict_violations

INITIAL_FILES: dict[str, str] = {
    "shop/__init__.py": "",
    "shop/core/__init__.py": "",
    "shop/core/base.py": (
        "class BaseModel:\n"
        '    """Base for persisted models."""\n'
        "\n"
        "    def save(self):\n"
        "        return True\n"
        "\n"
        "\n"
        "class Repository:\n"
        "    def get(self, key):\n"
        "        return key\n"
    ),
    "shop/orders/__init__.py": "",
    "shop/orders/models.py": (
        "from shop.core.base import BaseModel\n"
        "\n"
        "\n"
        "class Order(BaseModel):\n"
        "    def total(self):\n"
        "        return 0\n"
        "\n"
        "\n"
        "class OrderLine(BaseModel):\n"
        "    def amount(self):\n"
        "        return 1\n"
    ),
    "shop/products/__init__.py": "",
    "shop/products/catalog.py": (
        "from shop.core.base import BaseModel, Repository\n"
        "\n"
        "\n"
        "class Product(BaseModel):\n"
        "    pass\n"
        "\n"
        "\n"
        "def find_product(repo: Repository, sku: str) -> Product:\n"
        "    return repo.get(sku)\n"
    ),
    "shop/products/pricing.py": "def price(amount):\n    return amount * 2\n",
    "shop/cart/__init__.py": "",
    "shop/cart/cart.py": (
        "from shop.core.base import BaseModel\n"
        "from shop.orders.models import Order\n"
        "\n"
        "\n"
        "class Cart(BaseModel):\n"
        "    def add(self, order: Order) -> Order:\n"
        "        return order\n"
        "\n"
        "\n"
        "def add_item(order: Order) -> Order:\n"
        "    return Cart().add(order)\n"
    ),
    "shop/checkout/__init__.py": "",
    "shop/checkout/flow.py": (
        "from shop.cart.cart import add_item\n"
        "from shop.orders.models import Order\n"
        "from shop.products.catalog import find_product\n"
        "\n"
        "\n"
        "def checkout(order: Order) -> Order:\n"
        '    find_product(None, "sku")\n'
        "    return add_item(order)\n"
    ),
    # Imports a module that does not exist yet (added in step add_module).
    "shop/checkout/receipt.py": (
        "from shop.invoice.render import render_invoice\n"
        "\n"
        "\n"
        "def print_receipt():\n"
        "    return render_invoice()\n"
    ),
    # Calls a function it never imports: resolved by the global fuzzy tier.
    "shop/checkout/reminder.py": "def send_reminder():\n    return format_reminder_text()\n",
    "shop/notify/__init__.py": "",
    "shop/notify/text.py": 'def format_reminder_text():\n    return "reminder"\n',
    "shop/widget/__init__.py": "",
    "shop/widget/dark_mode.py": "def is_dark_mode_enabled():\n    return False\n",
    "shop/widget/banner.py": 'def banner_text():\n    return "sale"\n',
}


def _step_add_module(repo: Repo) -> None:
    repo.write("shop/invoice/__init__.py", "")
    repo.write("shop/invoice/render.py", 'def render_invoice():\n    return "invoice"\n')


def _step_ambiguity(repo: Repo) -> None:
    repo.write("shop/widget/reminders.py", 'def format_reminder_text():\n    return "widget"\n')


def _step_cascade(repo: Repo) -> None:
    text = (repo.path / "shop/core/base.py").read_text()
    repo.write("shop/core/base.py", "TABLE_PREFIX = 'shop_'\n\n\n" + text)


def _step_delete(repo: Repo) -> None:
    repo.git("rm", "-q", "shop/products/pricing.py")


def _step_rename(repo: Repo) -> None:
    (repo.path / "shop/marketing").mkdir(parents=True, exist_ok=True)
    repo.write("shop/marketing/__init__.py", "")
    repo.git("mv", "shop/widget/banner.py", "shop/marketing/banner.py")


def _step_comment_only(repo: Repo) -> None:
    text = (repo.path / "shop/orders/models.py").read_text()
    repo.write("shop/orders/models.py", "# Order models.\n# Persisted via BaseModel.\n" + text)


def _step_coupled_cascade(repo: Repo) -> None:
    text = (repo.path / "shop/orders/models.py").read_text()
    repo.write("shop/orders/models.py", text + "\n\ndef order_count():\n    return 0\n")


_COUPON = "\n\ndef apply_coupon(code: CouponCode) -> None:\n    return None\n"


def _step_same_name_classes(repo: Repo) -> None:
    """Two tests of one file each define ``Parent``: whichever node comes first, each ``Child`` extends its own."""
    body = "".join(
        f"    def test_{n}(self):\n        class Parent({base}):\n            pass\n\n        class Child(Parent):\n            pass\n\n"
        for n, base in (("zulu", "BaseModel"), ("alpha", "Repository"))
    )
    repo.write("shop/orders/shapes.py", f"from shop.core.base import BaseModel, Repository\n\n\nclass TestShapes:\n{body}")


def _step_same_name_classes_resolved_again(repo: Repo) -> None:
    path = "shop/core/base.py"
    repo.write(path, (repo.path / path).read_text() + "\n\nclass Extra(BaseModel):\n    pass\n")


def _step_external_type_added(repo: Repo) -> None:
    text = (repo.path / "shop/notify/text.py").read_text()
    repo.write("shop/notify/text.py", text + _COUPON)


def _step_external_type_removed(repo: Repo) -> None:
    text = (repo.path / "shop/notify/text.py").read_text()
    repo.write("shop/notify/text.py", text.replace(_COUPON, ""))


def _co_change(n: int) -> Callable[[Repo], None]:
    def apply(repo: Repo) -> None:
        for rel in ("shop/cart/cart.py", "shop/checkout/flow.py"):
            text = (repo.path / rel).read_text()
            repo.write(rel, text + f"\n\nCHANGE_{n} = {n}\n")

    return apply


_WORKFLOW = ".github/workflows/tests.yaml"


def _step_non_source_added(repo: Repo) -> None:
    """A commit that touches no Python file: CI config and docs only."""
    repo.write(_WORKFLOW, "name: tests\non: [push]\n")
    repo.write("docs/orders.md", "# Orders\n")


def _step_non_source_edited(repo: Repo) -> None:
    """File size and line count of a non-source file change: no Python file changes, yet a full build re-counts both."""
    repo.write(_WORKFLOW, "name: tests\non: [push, pull_request]\njobs:\n  test:\n    runs-on: ubuntu-latest\n")


# Steps named dirty_* are left uncommitted: agents query a live working tree, not only the last commit.
def _step_dirty_delete_function(repo: Repo) -> None:
    """Delete a function (and its call) in a file no earlier step touched, without committing."""
    repo.write("shop/checkout/receipt.py", "from shop.invoice.render import render_invoice\n\nRECEIPT_VERSION = 1\n")


def _step_dirty_second_file(repo: Repo) -> None:
    """Still dirty: one more source file and a non-source file."""
    text = (repo.path / "shop/marketing/banner.py").read_text()  # moved there by the rename step
    repo.write("shop/marketing/banner.py", text + '\n\ndef banner_color():\n    return "red"\n')
    repo.write("docs/orders.md", "# Orders\n\nHow orders flow.\n")


def _step_dirty_reverted(repo: Repo) -> None:
    """Throw the edits away: same HEAD, clean tree, but the stored graph still holds them."""
    repo.git("checkout", "--", ".")


def _step_after_dirty(repo: Repo) -> None:
    text = (repo.path / "shop/widget/dark_mode.py").read_text()
    repo.write("shop/widget/dark_mode.py", text + "\n\nDARK_MODE_DEFAULT = False\n")


STEPS: list[tuple[str, Callable[[Repo], None]]] = [
    ("add_module", _step_add_module),
    ("ambiguity", _step_ambiguity),
    ("cascade", _step_cascade),
    ("delete", _step_delete),
    ("rename", _step_rename),
    ("comment_only", _step_comment_only),
    ("co_change_1", _co_change(1)),
    ("co_change_2", _co_change(2)),
    ("co_change_3", _co_change(3)),
    ("coupled_cascade", _step_coupled_cascade),
    ("same_name_classes", _step_same_name_classes),
    ("same_name_classes_resolved_again", _step_same_name_classes_resolved_again),
    ("external_type_added", _step_external_type_added),
    ("external_type_removed", _step_external_type_removed),
    ("non_source_added", _step_non_source_added),
    ("non_source_edited", _step_non_source_edited),
    ("dirty_delete_function", _step_dirty_delete_function),
    ("dirty_second_file", _step_dirty_second_file),
    ("dirty_reverted", _step_dirty_reverted),
    ("after_dirty", _step_after_dirty),
]


class Repo:
    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.path, check=True, capture_output=True, text=True).stdout.strip()

    def write(self, rel: str, text: str) -> None:
        p = self.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def changed(self, old: str, new: str) -> set[str]:
        out = self.git("diff", "--name-only", "--no-renames", old, new)
        return {line for line in out.splitlines() if line}

    def dirty(self) -> set[str]:
        out = self.git("diff", "--name-only", "--no-renames", "HEAD")
        return {line for line in out.splitlines() if line}

    def tracked(self) -> set[str]:
        return set(self.git("ls-files").splitlines())


@dataclass
class StepResult:
    name: str
    sha: str
    changed: set[str]  # files changed by this commit
    changed_so_far: set[str]  # files changed by any commit since the initial build
    incremental: KnowledgeGraph
    full: KnowledgeGraph
    tracked: set[str]
    incremental_path_taken: bool
    incremental_search: SearchSidecars
    full_search: SearchSidecars
    db_diff: str = ""  # the databases themselves: "" when every row is equal
    db_patched: bool = False  # the update changed rows, it did not write the whole graph anew
    db_sizes: tuple[int, int] = (0, 0)  # bytes of the database file: after the updates, and of the full build
    diff: Layer1Diff = field(init=False)
    coupling_missing: Counter = field(init=False)
    coupling_stale: Counter = field(init=False)
    violations: list[Violation] = field(init=False)
    strict: list[Violation] = field(init=False)  # `check --strict`: every stored column, Layer 2 included

    def __post_init__(self) -> None:
        self.diff = diff_layer1(self.incremental, self.full)
        inc_c, full_c = _coupling(self.incremental), _coupling(self.full)
        self.coupling_missing, self.coupling_stale = full_c - inc_c, inc_c - full_c
        self.violations = check_invariants(self.incremental, baseline=self.full, tracked_files=self.tracked)
        self.strict = strict_violations(self.incremental, self.full)


@dataclass
class SearchSidecars:
    """What search serves from: text representations and the BM25 document IDs."""

    text_reprs: dict[str, str]
    bm25_doc_ids: list[str]

    def diff(self, full: SearchSidecars) -> dict[str, list[str]]:
        """Differences vs a full build: missing / stale / changed text, BM25 doc ID set."""
        inc_k, full_k = set(self.text_reprs), set(full.text_reprs)
        return {
            "missing_text": sorted(full_k - inc_k),
            "stale_text": sorted(inc_k - full_k),
            "changed_text": sorted(k for k in inc_k & full_k if self.text_reprs[k] != full.text_reprs[k]),
            "missing_docs": sorted(set(full.bm25_doc_ids) - set(self.bm25_doc_ids)),
            "stale_docs": sorted(set(self.bm25_doc_ids) - set(full.bm25_doc_ids)),
        }


def load_search(db: Path) -> SearchSidecars:
    index_dir = resolve_graph(db).parent
    text = json.loads((index_dir / "text_representations.json").read_text())
    docs = json.loads((index_dir / "bm25_index.json").read_text())["doc_ids"]
    return SearchSidecars(text, docs)


def _coupling(graph: KnowledgeGraph) -> Counter:
    """COUPLED_WITH pairs (unordered) with their co-change count: deterministic from git history."""
    return Counter(
        (tuple(sorted((e.source_id, e.target_id))), (e.metadata or {}).get("co_change_count"))
        for e in graph.iter_edges()
        if e.type == EdgeType.COUPLED_WITH
    )


def as_it_was(folder: Path, *names: str) -> list[Path]:
    """The state that builds of these names, one after the other, left while they shared it: one CURRENT, each revision with
    copies of the other names' last databases. Kuzu wrote those, so this version cannot read them."""
    revisions: list[Path] = []
    for name in names:
        own = RevisionStore(state_of(folder / name))
        built = own.current()
        assert built is not None
        there = folder / GRAPHS_DIR / built.rev
        there.parent.mkdir(exist_ok=True)
        shutil.move(built.path, there)
        (there / "graph.db").unlink()
        (there / name).write_bytes(b"KUZU and more")
        for file in revisions[-1].glob("*.db") if revisions else ():
            shutil.copy2(file, there / file.name)
        shutil.rmtree(own.state_dir)
        revisions.append(there)
    (folder / CURRENT_FILE).write_text(json.dumps({"rev": revisions[-1].name, "sha": ""}))
    return revisions


def as_before_the_sums(graph: Path) -> None:
    """The stored graph as a build made it that kept no sums of its files."""
    (graph / "sums.json").unlink(missing_ok=True)
    manifest = json.loads((graph / "manifest.json").read_text())
    (graph / "manifest.json").write_text(json.dumps({name: value for name, value in manifest.items() if name != "keeps_sums"}))


def build(repo: Path, db: Path, *, incremental: bool) -> str:
    """Run `code-intel build` in-process; return its output (raises on failure)."""
    from code_intel.cli import cli

    args = ["build", "--repo", str(repo), "--db", str(db), "--verbose"]
    if incremental:
        args.append("--incremental")
    res = CliRunner().invoke(cli, args, catch_exceptions=False)
    if res.exit_code != 0:
        raise RuntimeError(f"build failed ({res.exit_code}):\n{res.output}")
    return res.output


def stored_db_rows(db: Path) -> tuple[Counter, Counter]:
    """Every row the database at ``db`` holds: nodes and edges with all their columns, as comparable tuples.

    The pickles say what a build meant to store; this reads what the database holds. An incremental build patches a
    copy of the previous revision's database (GraphStore.update), so only the database itself can show that the
    patch landed exactly. Edges are a multiset: a duplicate row is a difference.
    """
    from code_intel.db import SYMBOL_COLUMNS, GraphStore

    adapter = GraphStore(db)
    adapter.init_db(read_only=True)
    try:
        nodes = Counter(adapter.query(f"SELECT {SYMBOL_COLUMNS} FROM CodeNode"))  # without its number, which is the store's own
        edges = Counter(adapter.query("SELECT * FROM CodeRelation"))
    finally:
        adapter.close()
    return nodes, edges


def stored_db_diff(a: Path, b: Path, examples: int = 3) -> str:
    """'' when the two databases hold the same rows, else a short account of the first differences."""
    (na, ea), (nb, eb) = stored_db_rows(a), stored_db_rows(b)
    parts = []
    for label, x, y in (("nodes", na, nb), ("edges", ea, eb)):
        extra, missing = x - y, y - x
        if extra or missing:
            parts.append(f"{label}: {sum(extra.values())} only in the first, {sum(missing.values())} only in the second, "
                         f"e.g. {list(extra)[:examples]} vs {list(missing)[:examples]}")
    return "; ".join(parts)


def load(db: Path) -> KnowledgeGraph:
    graph = load_graph(resolve_graph(db).parent)
    return graph


def run_replay(
    workdir: Path,
    steps: list[tuple[str, Callable[[Repo], None]]] | None = None,
    *,
    initial_files: dict[str, str] = INITIAL_FILES,
    start: Iterable[Callable[[Repo], None]] = (),
) -> list[StepResult]:
    """Build the fixture history: incremental chain vs full build at every commit. *start* is what else belongs to the
    first commit."""
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        os.environ.pop(key, None)  # embeddings stay off: no network, no keys

    repo = Repo(workdir / "repo")
    for rel, text in initial_files.items():
        repo.write(rel, text)
    for apply in start:
        apply(repo)
    prev = repo.commit("initial shop")

    inc_db = workdir / "inc" / "graph.db"
    build(repo.path, inc_db, incremental=False)

    results: list[StepResult] = []
    so_far: set[str] = set()
    prev_dirty: set[str] = set()
    for i, (name, apply) in enumerate(steps or STEPS, start=1):
        apply(repo)
        if name.startswith("dirty_"):  # left uncommitted: the builds read the working tree
            sha = repo.git("rev-parse", "HEAD")
            dirty = repo.dirty()
            changed, prev_dirty = dirty | prev_dirty, dirty
        else:
            sha = repo.commit(name)
            changed, prev_dirty = repo.changed(prev, sha) | prev_dirty, set()
        out = build(repo.path, inc_db, incremental=True)
        full_db = workdir / f"full_{i}" / "graph.db"
        so_far |= changed
        build(repo.path, full_db, incremental=False)
        results.append(
            StepResult(
                name=name,
                sha=sha,
                changed=changed,
                changed_so_far=set(so_far),
                incremental=load(inc_db),
                full=load(full_db),
                tracked=repo.tracked(),
                incremental_path_taken="Incremental build complete" in out,
                incremental_search=load_search(inc_db),
                full_search=load_search(full_db),
                db_diff=stored_db_diff(inc_db, full_db),
                db_patched="Rows changed: " in out,
                db_sizes=(resolve_graph(inc_db).stat().st_size, resolve_graph(full_db).stat().st_size),
            )
        )
        prev = sha
    return results
