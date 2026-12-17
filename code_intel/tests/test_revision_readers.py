"""Every command that reads a graph finds it through CURRENT (published revisions).

With revisions, ``<state>/`` holds only CURRENT, ``graphs/`` and the build lock; the graph's files
live in ``graphs/<rev>/``. A reader that joins ``Path(db).parent / "graph.pickle"`` or checks
``<state>/graph.db`` in place finds nothing and reports "no graph" (PR #20's commands and the agent
hook did, before they went through ``resolve_graph`` / ``graph_dir``).

The fixture builds twice, so CURRENT names the second revision and nothing graph-like sits at the
state root, then every read command runs against ``--db <state>/graph.db``. A new reader that
forgets to resolve fails here.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.differential import Repo, build

FILES = {
    "shop/__init__.py": "",
    "shop/orders.py": (
        "def order_total(items):\n    return sum(price(item) for item in items)\n\n\ndef price(item):\n    return item * 2\n"
    ),
    "shop/checkout.py": ("from shop.orders import order_total\n\n\ndef checkout(items):\n    return order_total(items)\n"),
}


@pytest.fixture(scope="module")
def published(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("readers")
    repo = Repo(tmp / "repo")
    for rel, text in FILES.items():
        repo.write(rel, text)
    repo.commit("initial shop")
    db = repo.path / ".code-intel" / "graph.db"  # the default location, as agents and the hook expect
    build(repo.path, db, incremental=False)
    repo.write("shop/cart.py", "from shop.checkout import checkout\n\n\ndef pay(items):\n    return checkout(items)\n")
    repo.commit("cart")
    build(repo.path, db, incremental=True)
    state = db.parent
    assert (state / "CURRENT").exists()
    leftovers = [n for n in ("graph.db", "graph.pickle", "manifest.json", "bm25_index.json") if (state / n).exists()]
    assert leftovers == [], f"files at the state root would hide a reader that does not resolve: {leftovers}"
    return repo, db


READ_COMMANDS = [
    pytest.param(["where", "order_total"], True, id="where"),
    pytest.param(["callers", "order_total"], True, id="callers"),
    pytest.param(["impact", "order_total"], True, id="impact"),
    pytest.param(["dead"], True, id="dead"),
    pytest.param(["diff-impact", "HEAD~1..HEAD"], True, id="diff-impact"),
    pytest.param(["prepush", "--base", "HEAD~1"], True, id="prepush"),
    pytest.param(["pr", "--base", "HEAD~1", "--head", "HEAD"], True, id="pr"),
    pytest.param(["trace", "pay", "order_total"], False, id="trace"),
    pytest.param(["span"], True, id="span"),
    pytest.param(["why", "order_total"], True, id="why"),
    pytest.param(["check"], True, id="check"),
    pytest.param(["status"], True, id="status"),
]


@pytest.mark.parametrize(("args", "takes_repo"), READ_COMMANDS)
def test_read_command_follows_current(published, args, takes_repo):
    repo, db = published
    extra = ["--db", str(db)] + (["--repo", str(repo.path)] if takes_repo else [])
    res = CliRunner().invoke(cli, args + extra, catch_exceptions=False)
    assert "no graph" not in res.output.lower(), res.output
    assert res.exit_code == 0, res.output


def test_docs_follows_current(published, tmp_path):
    repo, db = published
    res = CliRunner().invoke(
        cli, ["docs", "--repo", str(repo.path), "--db", str(db), "--out", str(tmp_path / "docs")], catch_exceptions=False
    )
    assert res.exit_code == 0, res.output
    assert (tmp_path / "docs" / "index.md").exists()


def test_agent_hook_follows_current(published):
    from code_intel.agent.augmentation import augment_tool_call

    repo, _ = published
    event = {"tool_name": "Grep", "tool_input": {"pattern": "order_total"}, "cwd": str(repo.path)}
    out = augment_tool_call(event, str(repo.path))
    assert out is not None and "not found" not in out, out
    assert "order_total" in out


def test_adapter_opened_on_the_state_path_reads_the_published_revision(published):
    from code_intel.db import KuzuAdapter

    _, db = published
    adapter = KuzuAdapter(db)
    adapter.init_db(read_only=True)
    rows = adapter.query("MATCH (n:CodeNode) WHERE n.name = 'pay' RETURN count(n)")
    assert rows and rows[0][0] == 1  # `pay` exists only in the second (published) revision
    assert not db.exists()  # nothing was created at the state root


def test_explore_serves_the_state_path_so_it_follows_new_revisions(published, monkeypatch):
    """`explore` must hand the server the state path: a resolved revision path pins it to the graph it started on."""
    import code_intel.explorer.app as app_module
    import code_intel.explorer.command as command

    repo, db = published
    seen = {}
    monkeypatch.setattr(command, "STATIC_DIR", repo.path)  # any directory with an index.html
    (repo.path / "index.html").write_text("<html></html>")
    monkeypatch.setattr(app_module, "create_serve_app", lambda path, **kw: seen.setdefault("db", Path(path)))
    monkeypatch.setattr(command.uvicorn, "run", lambda *a, **kw: None)
    res = CliRunner().invoke(cli, ["explore", "--db", str(db), "--no-browser"], catch_exceptions=False)
    assert res.exit_code == 0, res.output
    assert seen["db"] == db


def test_eval_tools_given_the_state_directory_read_the_published_revision(published):
    """Harnesses pass ``.code-intel``; since revisions, the pickle lives under ``graphs/<rev>/``, not there."""
    import eval.dogfood as dogfood
    from eval.retrieval.queries import load_graph

    _repo, db = published
    for graph in (load_graph(db.parent), dogfood._load(db)):
        assert any(n.name == "pay" for n in graph.iter_nodes())  # the second (incremental) revision


ROOT = Path(__file__).resolve().parents[2]
# Each reads a path that is already a revision directory, or resolves it first.
_PICKLE_READERS = {
    "code_intel/cli.py",
    "code_intel/freshness/refresh.py",  # reads the private copy that the build seeded from the resolved revision
    "code_intel/graph_diff.py",
    "code_intel/synthesis/module_docs.py",
    "search/symbols.py",
    "eval/dogfood.py",
    "eval/perf/storage_delta.py",  # resolves CURRENT once through eval.perf.bench.active_dir, then reads both files
}


def test_graph_pickles_are_read_only_where_the_revision_is_resolved():
    """A new reader that joins "graph.pickle" onto a --db folder would miss the published revision; use
    code_intel.graph_diff.load_graph (a file, a revision directory or a state directory) instead."""
    found = set()
    for folder in ("code_intel", "pipeline", "search", "eval"):
        for path in (ROOT / folder).rglob("*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if "/tests/" in rel:
                continue
            if "KnowledgeGraph.deserialize(" in path.read_text(encoding="utf-8", errors="replace"):
                found.add(rel)
    assert found <= _PICKLE_READERS, sorted(found - _PICKLE_READERS)
