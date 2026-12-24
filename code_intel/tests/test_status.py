"""Freshness SLO: `code-intel status` and the per-publish update records."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.freshness import status as fs
from code_intel.freshness.revisions import CURRENT_FILE, RevisionStore
from code_intel.tests.differential import INITIAL_FILES, Repo


@pytest.fixture(autouse=True)
def _no_embedding_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)


def _cli(*args: str):
    from code_intel.cli import cli

    return CliRunner().invoke(cli, list(args))


def _shop(tmp_path: Path) -> Repo:
    repo = Repo(tmp_path / "repo")
    for rel, text in INITIAL_FILES.items():
        repo.write(rel, text)
    repo.commit("initial shop")
    return repo


def test_status_tracks_revision_head_lag_and_updates(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    state = db.parent
    s = fs.freshness_status(repo.path, state)
    assert not s["built"] and s["commits_behind"] is None and s["updates"]["count"] == 0
    assert s["building"] is False and not state.exists()  # a question makes no folder

    res = _cli("build", "--repo", str(repo.path), "--db", str(db))
    assert res.exit_code == 0, res.output
    s = fs.freshness_status(repo.path, state)
    cur = RevisionStore(state).current()
    assert cur is not None
    assert s["revision"] == cur.rev and s["graph_sha"] == s["head"] == cur.sha
    assert s["commits_behind"] == 0 and s["lag_s"] == 0 and s["layer2"] == "complete" and s["building"] is False
    # The first build is a bootstrap: its lag is the checkout's age, so it is logged but is not an update.
    assert s["updates"]["count"] == 0 and s["updates"]["last"] is None
    (boot,) = fs.read_updates(state)
    assert boot["rev"] == cur.rev and boot["update"] is False and boot["incremental"] is False and boot["build_s"] > 0

    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total\n")
    repo.commit("one")
    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total * 1\n")
    repo.commit("two")
    s = fs.freshness_status(repo.path, state)
    assert s["commits_behind"] == 2 and s["lag_s"] is not None and s["lag_s"] >= 0
    assert "2 commit(s) behind" in fs.format_status(s)

    with RevisionStore(state).lock():
        assert fs.freshness_status(repo.path, state)["building"] is True

    res = _cli("build", "--repo", str(repo.path), "--db", str(db), "--incremental")
    assert res.exit_code == 0, res.output
    s = fs.freshness_status(repo.path, state)
    last = s["updates"]["last"]
    assert s["commits_behind"] == 0 and s["updates"]["count"] == 1 and last["incremental"] is True
    assert last["update"] is True and last["build_s"] > 0 and last["lag_s"] >= 0  # commit → queryable
    assert s["updates"]["lag_p50_s"] == last["lag_s"]  # the bootstrap's lag does not enter the percentiles


def test_status_reports_pending_layer2_from_current(tmp_path: Path) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    assert _cli("build", "--repo", str(repo.path), "--db", str(db)).exit_code == 0
    record = json.loads((db.parent / CURRENT_FILE).read_text())
    (db.parent / CURRENT_FILE).write_text(json.dumps({**record, "layer2": "pending"}))
    assert fs.freshness_status(repo.path, db.parent)["layer2"] == "pending"


def test_status_command_text_json_and_slo_exit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _shop(tmp_path)
    db = tmp_path / ".code-intel" / "graph.db"
    res = _cli("status", "--repo", str(repo.path), "--db", str(db))
    assert res.exit_code == 1 and "none" in res.output  # nothing built

    assert _cli("build", "--repo", str(repo.path), "--db", str(db)).exit_code == 0
    res = _cli("status", "--repo", str(repo.path), "--db", str(db))
    assert res.exit_code == 0 and "up to date" in res.output and "none since the first build" in res.output
    res = _cli("status", "--repo", str(repo.path), "--db", str(db), "--json")
    assert res.exit_code == 0 and json.loads(res.output)["commits_behind"] == 0

    repo.write("shop/cart/discount.py", "def apply_discount(total):\n    return total\n")
    # Dated a minute back: the lag counts from the commit's whole second and is rounded to 0.1 s, so a commit made just
    # after a second began could read 0.0 s behind and pass --max-lag 0.
    monkeypatch.setenv("GIT_COMMITTER_DATE", f"@{int(time.time()) - 60} +0000")
    repo.commit("unbuilt")
    res = _cli("status", "--repo", str(repo.path), "--db", str(db), "--max-lag", "3600")
    assert res.exit_code == 0  # behind, but within the SLO
    res = _cli("status", "--repo", str(repo.path), "--db", str(db), "--max-lag", "0")
    assert res.exit_code == 4 and "SLO" in res.output


def test_quantile_is_nearest_rank() -> None:
    assert fs._quantile([559108.7, 3.6], 0.5) == 3.6  # p50 of two: the lower, not the larger
    assert fs._quantile([float(v) for v in range(1, 21)], 0.95) == 19.0  # p95 of 20: the 19th, not the maximum
    assert fs._quantile([5.0], 0.95) == 5.0 and fs._quantile([], 0.5) is None


def test_update_records_are_trimmed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fs, "KEEP_UPDATES", 5)
    for i in range(12):
        fs.record_update(tmp_path, tmp_path, rev=f"r{i}", sha="", build_s=0.1 * i, incremental=True)
    kept = fs.read_updates(tmp_path)
    assert 5 <= len(kept) <= 10 and kept[-1]["rev"] == "r11" and kept[-1]["lag_s"] is None
