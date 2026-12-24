"""Server configuration: CODE_INTEL_DB / CODE_INTEL_REPO, the recorded repo root, the wheel contents."""

from __future__ import annotations

import asyncio
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli

ROOT = Path(__file__).resolve().parents[2]
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]


def _shop(root: Path) -> Path:
    repo = root / "shop"
    (repo / "shop").mkdir(parents=True)
    (repo / "shop" / "__init__.py").write_text("")
    (repo / "shop" / "orders.py").write_text("def place_order(cart):\n    return checkout(cart)\n\n\ndef checkout(cart):\n    return cart\n")
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run([*GIT, "add", "-A"], cwd=repo, check=True)
    subprocess.run([*GIT, "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


@pytest.fixture(scope="module")
def outside_db(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, Path]:
    """A graph stored away from its repo (not <repo>/.code-intel), the layout where the old guess failed."""
    root = tmp_path_factory.mktemp("cfg")
    repo = _shop(root)
    db = root / "graphs" / "shop" / "graph.db"
    res = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert res.exit_code == 0, res.output
    return repo, db


def test_manifest_records_repo_root(outside_db) -> None:
    from code_intel.freshness.revisions import resolve_graph
    from pipeline.fingerprint import BuildManifest, resolve_repo_root

    repo, db = outside_db
    manifest = BuildManifest.load(resolve_graph(db).parent)  # written into the published revision
    assert manifest is not None
    assert manifest.repo_root == str(repo.resolve())
    assert resolve_repo_root(db) == repo.resolve()
    assert resolve_repo_root(db, "/elsewhere") == Path("/elsewhere").resolve()


def test_resolve_repo_root_falls_back_to_the_folder_above(tmp_path: Path) -> None:
    from pipeline.fingerprint import resolve_repo_root

    db = tmp_path / "repo" / ".code-intel" / "graph.db"
    db.parent.mkdir(parents=True)
    assert resolve_repo_root(db) == (tmp_path / "repo").resolve()


def test_resolve_repo_root_falls_back_above_the_state_dir_of_a_revision(tmp_path: Path) -> None:
    """A published revision lives two folders deeper (``.code-intel/graphs/<rev>/graph.db``); with no manifest the
    repo is still the folder above ``.code-intel``, whether the caller passes the state path or the revision path."""
    from code_intel.freshness.revisions import RevisionStore
    from pipeline.fingerprint import resolve_repo_root

    state = tmp_path / "repo" / ".code-intel"
    rev = RevisionStore(state).publish(RevisionStore(state).stage()).path
    assert resolve_repo_root(rev / "graph.db") == (tmp_path / "repo").resolve()
    assert resolve_repo_root(state / "graph.db") == (tmp_path / "repo").resolve()


def test_detect_changes_runs_in_the_recorded_repo(outside_db, monkeypatch: pytest.MonkeyPatch) -> None:
    from code_intel.explorer.app import create_mcp_server

    repo, db = outside_db
    monkeypatch.setenv("CODE_INTEL_TOOLS", "core,detect_changes")  # opt-in since the 5-tool default surface
    (repo / "shop" / "orders.py").write_text("def place_order(cart):\n    return checkout(cart) or 1\n\n\ndef checkout(cart):\n    return cart\n")
    try:
        out = asyncio.run(create_mcp_server(db).call_tool("detect_changes", {}))
        text = str(out)
        assert "place_order" in text, text[:600]
    finally:
        subprocess.run(["git", "checkout", "-q", "--", "."], cwd=repo, check=True)


def test_stdio_server_reads_code_intel_db(monkeypatch: pytest.MonkeyPatch, outside_db) -> None:
    import code_intel.mcp.stdio_server as server

    repo, db = outside_db
    seen = {}

    class FakeMCP:
        def run(self, transport: str) -> None:
            seen["transport"] = transport

    def fake_create(db_path, verbose=False, repo_path=None):
        seen.update(db=db_path, repo=repo_path)
        return FakeMCP()

    monkeypatch.setattr(server, "create_mcp_server", fake_create)
    res = CliRunner().invoke(server.cli, [], env={"CODE_INTEL_DB": str(db), "CODE_INTEL_REPO": str(repo)})
    assert res.exit_code == 0, res.output
    assert seen == {"db": db, "repo": str(repo), "transport": "stdio"}
    res = CliRunner().invoke(server.cli, [], env={"CODE_INTEL_DB": str(db.parent / "missing.db")})
    assert res.exit_code == 1 and "missing.db" in res.output


def test_the_help_of_the_stdio_server_names_the_command_that_was_typed() -> None:
    command = [sys.executable, "-P", "-m", "code_intel.mcp.server", "--help"]
    said = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL, check=True).stdout
    assert said.startswith("Usage: python -P -m code_intel.mcp.server ")


def test_serve_reads_code_intel_db_and_repo(monkeypatch: pytest.MonkeyPatch, outside_db) -> None:
    import code_intel.explorer.app as app_mod
    import code_intel.explorer.command as command
    from code_intel.commands import cli

    repo, db = outside_db
    seen = {}
    # serve imports create_serve_app lazily (fastapi + mcp cost ~0.35-1 s at import), so patch it where it lives
    monkeypatch.setattr(app_mod, "create_serve_app", lambda db_path, **kw: seen.update(db=db_path, repo=kw.get("repo_path")))
    monkeypatch.setattr(command.uvicorn, "run", lambda *a, **k: None)
    res = CliRunner().invoke(cli, ["serve"], env={"CODE_INTEL_DB": str(db), "CODE_INTEL_REPO": str(repo)})
    assert res.exit_code == 0, res.output
    assert Path(seen["db"]) == db and seen["repo"] == str(repo)


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv to build the wheel")
def test_wheel_leaves_out_tests_and_frontend_sources(tmp_path: Path) -> None:
    import zipfile

    root = ROOT
    res = subprocess.run(["uv", "build", "--wheel", "--out-dir", str(tmp_path), str(root)], capture_output=True, text=True)
    if res.returncode != 0:
        pytest.skip(f"wheel build unavailable here: {res.stderr[-300:]}")
    names = zipfile.ZipFile(next(tmp_path.glob("*.whl"))).namelist()
    assert any(n.startswith("code_intel/cli.py") for n in names)
    assert any(n.startswith("pipeline/") for n in names) and any(n.startswith("search/") for n in names)
    assert not [n for n in names if n.startswith(("code_intel/tests/", "code_intel/explorer/frontend/"))]
