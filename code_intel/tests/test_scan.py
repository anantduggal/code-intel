"""Tests for pipeline/scan.py (one scan per repo, include/exclude patterns) and its build integration."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.freshness.revisions import resolve_graph
from code_intel.graph_diff import diff_graphs, load_graph
from pipeline.file_walker import walk_repo
from pipeline.scan import PathFilter, Scanner, build_scan_context, compile_pattern, read_pattern_file, tracked_files
from pipeline.ts_file_walker import walk_ts_repo


@pytest.mark.parametrize(
    "pattern, yes, no",
    [
        ("vendor/", ["vendor/a.py", "src/vendor/b/c.py"], ["vendors/a.py", "src/vendor.py", "vendor"]),
        ("/vendor/", ["vendor/a.py"], ["src/vendor/a.py"]),
        ("*_pb2.py", ["orders_pb2.py", "a/b/orders_pb2.py"], ["orders_pb2.pyi", "orders.py"]),
        ("**/migrations/**", ["migrations/0001.py", "app/migrations/0001.py"], ["app/migration.py"]),
        ("src/gen/**", ["src/gen/a.py", "src/gen/x/y.py"], ["lib/src/gen/a.py"]),
        ("/tools/*.py", ["tools/run.py"], ["tools/x/run.py", "a/tools/run.py"]),
        ("docs", ["docs/index.py", "a/docs", "a/docs/x.py"], ["docsite/x.py"]),
        ("*.min.js", ["static/app.min.js"], ["static/app.js"]),
        ("a?c.py", ["abc.py"], ["abbc.py", "a/c.py"]),
    ],
)
def test_pattern_shapes(pattern: str, yes: list[str], no: list[str]) -> None:
    rx = compile_pattern(pattern)
    for p in yes:
        assert rx.match(p), (pattern, p)
    for p in no:
        assert not rx.match(p), (pattern, p)


def test_filter_include_allowlist_counts_and_fingerprint() -> None:
    f = PathFilter(exclude=["vendor/", "*_pb2.py", "vendor/"], include=["src/**", "*.toml"])
    assert f.exclude == ("vendor/", "*_pb2.py")  # deduped
    kept = [p for p in ["src/a.py", "src/vendor/b.py", "src/orders_pb2.py", "pyproject.toml", "tests/t.py"] if f(p)]
    assert kept == ["src/a.py", "pyproject.toml"]
    assert f.summary() == {"*_pb2.py": 1, "<not included>": 1, "vendor/": 1}
    assert f.keep("tests/t.py", count=False) is False and f.summary()["<not included>"] == 1
    assert f.fingerprint() == PathFilter(exclude=["*_pb2.py", "vendor/"], include=["*.toml", "src/**"]).fingerprint()
    assert PathFilter().fingerprint() is None and not PathFilter()


def test_read_pattern_file(tmp_path: Path) -> None:
    p = tmp_path / "ex.txt"
    p.write_text("# generated code\n*_pb2.py\n\n  vendor/  \n")
    assert read_pattern_file(p) == ["*_pb2.py", "vendor/"]


# ---------------------------------------------------------------------------
# Build integration
# ---------------------------------------------------------------------------

_G = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]


def _commit(repo: Path, msg: str) -> None:
    subprocess.run([*_G, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*_G, "commit", "-q", "-m", msg], cwd=repo, check=True)


def _shop(tmp_path: Path) -> Path:
    repo = tmp_path / "shop"
    files = {
        "shop/__init__.py": "",
        "shop/orders.py": "from shop.cart import total\n\ndef place_order(items):\n    return total(items)\n",
        "shop/cart.py": "def total(items):\n    return sum(items)\n",
        "shop/orders_pb2.py": "def SerializeToString():\n    return b''\n",
        "vendor/widgetlib/core.py": "def render():\n    return 1\n",
        "app/migrations/0001_initial.py": "def forwards():\n    pass\n",
    }
    for rel, text in files.items():
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (repo / rel).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    _commit(repo, "init")
    return repo


def _paths(db_dir: Path) -> set[str]:
    return {n.file_path for n in load_graph(db_dir).iter_nodes() if n.file_path}


def test_build_excludes_patterns_from_cli_file_and_config(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    full = tmp_path / "full" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(full)]).exit_code == 0
    assert {"vendor/widgetlib/core.py", "shop/orders_pb2.py", "app/migrations/0001_initial.py"} <= _paths(full.parent)

    (repo / ".code-intel.toml").write_text('[exclude]\npatterns = ["**/migrations/**"]\n')
    exfile = tmp_path / "excludes.txt"
    exfile.write_text("# generated\n*_pb2.py\n")
    db = tmp_path / "ex" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--exclude", "vendor/", "--exclude-file", str(exfile)])
    assert res.exit_code == 0, res.output
    paths = _paths(db.parent)
    assert not any(p.startswith(("vendor", "app")) or p.endswith("_pb2.py") for p in paths), sorted(paths)
    assert {"shop/orders.py", "shop/cart.py"} <= paths
    assert "Excluded 3 be file(s) by pattern" in res.output
    manifest = json.loads((resolve_graph(db).parent / "manifest.json").read_text())
    assert manifest["path_filter"] and manifest["excluded"] == {"be": {"**/migrations/**": 1, "*_pb2.py": 1, "vendor/": 1}}


def test_no_patterns_means_no_manifest_filter(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / "o" / "graph.db"
    assert CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)]).exit_code == 0
    manifest = json.loads((resolve_graph(db).parent / "manifest.json").read_text())
    assert manifest["path_filter"] is None and manifest["excluded"] == {}


def test_incremental_ignores_excluded_edits_and_rebuilds_on_new_patterns(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / "inc" / "graph.db"
    args = ["build", "--repo", str(repo), "--db", str(db), "--exclude", "vendor/"]
    assert CliRunner().invoke(cli, args).exit_code == 0
    before = load_graph(db.parent)

    (repo / "vendor" / "widgetlib" / "core.py").write_text("def render():\n    return 2\n\ndef extra():\n    return 3\n")
    _commit(repo, "vendor bump")
    res = CliRunner().invoke(cli, [*args, "--incremental", "--verbose"])
    assert res.exit_code == 0, res.output
    assert "falling back" not in res.output, res.output
    after = load_graph(db.parent)
    assert not any(n.file_path.startswith("vendor") for n in after.iter_nodes() if n.file_path)
    assert {n.id for n in after.iter_nodes()} == {n.id for n in before.iter_nodes()}

    res2 = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db), "--incremental", "--verbose"])
    assert res2.exit_code == 0, res2.output
    assert "Include/exclude patterns changed -- falling back to full build" in res2.output
    assert any(n.file_path.startswith("vendor") for n in load_graph(db.parent).iter_nodes() if n.file_path)


def _web(tmp_path: Path) -> Path:
    web = tmp_path / "web"
    files = {
        "src/cart.ts": "export function total(items: number[]): number {\n  return items.reduce((a, b) => a + b, 0);\n}\n",
        "src/orders.ts": "import { total } from './cart';\n\nexport function placeOrder(items: number[]): number {\n  return total(items);\n}\n",
        "tests/fixtures/carts.ts": "export function sampleCart(): number[] {\n  return [1, 2];\n}\n",
    }
    # Enough sources that one changed file stays under the share that sends a refresh to a full build.
    for name in ("tax", "discount", "shipping", "invoice"):
        files[f"src/{name}.ts"] = f"export function {name}(amount: number): number {{\n  return amount;\n}}\n"
    for rel, text in files.items():
        (web / rel).parent.mkdir(parents=True, exist_ok=True)
        (web / rel).write_text(text)
    subprocess.run(["git", "init", "-q"], cwd=web, check=True)
    _commit(web, "init")
    return web


def test_typescript_edits_under_an_excluded_folder_leave_the_refresh_equal_to_a_full_build(tmp_path: Path) -> None:
    """The TypeScript twin of the test above: test data is left out identically by both builds, on every column."""
    web = _web(tmp_path)
    flags = ["--repo", str(web), "--frontend", str(web), "--exclude", "tests/"]
    refreshed = tmp_path / "inc" / "graph.db"
    assert CliRunner().invoke(cli, ["build", *flags, "--db", str(refreshed)]).exit_code == 0

    fixtures = web / "tests" / "fixtures" / "carts.ts"
    fixtures.write_text(fixtures.read_text() + "\nexport function emptyCart(): number[] {\n  return [];\n}\n")
    cart = web / "src" / "cart.ts"
    cart.write_text(cart.read_text() + "\nexport function count(items: number[]): number {\n  return items.length;\n}\n")
    _commit(web, "a fixture and a source edit in one commit")
    res = CliRunner().invoke(cli, ["build", *flags, "--db", str(refreshed), "--incremental", "--verbose"])
    assert res.exit_code == 0, res.output
    assert "falling back" not in res.output, res.output

    full = tmp_path / "full" / "graph.db"
    assert CliRunner().invoke(cli, ["build", *flags, "--db", str(full)]).exit_code == 0
    after, rebuilt = load_graph(refreshed.parent), load_graph(full.parent)
    assert not any("tests/" in n.file_path for n in after.iter_nodes() if n.file_path)
    assert any(n.name == "count" for n in after.iter_nodes())  # the source edit did land
    assert diff_graphs(after, rebuilt, all_columns=True).identical


def test_multi_repo_config_builds_every_repo(tmp_path: Path) -> None:
    """Several [[repos]] used to be refused; now each is built under its mount (test_workspace_build.py has the rest)."""
    repo = _shop(tmp_path)
    (repo / ".code-intel.toml").write_text("[[repos]]\npath = '.'\n[[repos]]\nname = 'web'\npath = '.'\n")
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(tmp_path / "x" / "graph.db")])
    assert res.exit_code == 0, res.output
    assert "Repositories: 2" in res.output


def test_a_walk_without_a_scan_leaves_out_what_a_link_takes_out(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    for name in ("away.py", "away.ts"):
        (tmp_path / name).write_text("")
        (repo / name).symlink_to(tmp_path / name)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    for graph in (walk_repo(repo), walk_ts_repo(repo, subdirs=None)):
        assert [n.id for n in graph.iter_nodes() if "away" in n.id] == []
    assert Scanner().files(repo) == tracked_files(repo)


def test_scanner_lists_each_root_once(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _shop(tmp_path)
    calls = []
    import pipeline.scan as scan_mod

    real = scan_mod._tracked
    monkeypatch.setattr(scan_mod, "_tracked", lambda root: calls.append(root) or real(root))
    s = Scanner()
    assert s.files(repo) == s.files(repo / ".") and len(calls) == 1
    ctx = build_scan_context(repo, ["vendor/"])
    kw = ctx.walk_kwargs("fe", tmp_path / "not-a-repo")
    assert kw["files"] is None and kw["path_filter"] is ctx.fe  # walker falls back to its own listing
