"""Builds without embedding credentials are quiet about embeddings (full and incremental)."""

from __future__ import annotations

from click.testing import CliRunner

from code_intel.cli import cli


def _build(repo, db, *extra):
    return CliRunner().invoke(cli, ["build", "--repo", str(repo.path), "--db", str(db), *extra],
                              catch_exceptions=False)


def test_no_embedding_warning_without_credentials(git_repo, tmp_path, monkeypatch) -> None:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)
    repo = git_repo("shop")
    repo.write("shop/cart.py", "def total():\n    return 1\n")
    repo.commit("init")
    db = tmp_path / "state" / "graph.db"

    full = _build(repo, db)
    noop = _build(repo, db, "--incremental")
    repo.write("shop/cart.py", "def total():\n    return 2\n")
    repo.commit("change")
    inc = _build(repo, db, "--incremental")

    for res in (full, noop, inc):
        assert res.exit_code == 0, res.output
        assert "Embedding index skipped" not in res.output
        assert "CREDENTIALS" not in res.output


def test_configured_but_failing_embeddings_still_warn(git_repo, tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("GCP_CREDENTIALS_JSON", "{not json")
    repo = git_repo("shop")
    repo.write("shop/cart.py", "def total():\n    return 1\n")
    repo.commit("init")
    res = _build(repo, tmp_path / "state" / "graph.db")
    assert res.exit_code == 0, res.output
    assert "Warning: Embedding index skipped" in res.output
