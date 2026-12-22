import json
import time

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.graph import KnowledgeGraph
from code_intel.profiling import count_work
from code_intel.tests.differential import Repo


def test_profile_is_opt_in_and_tracks_actual_build_path(tmp_path, monkeypatch):
    normalize = KnowledgeGraph.normalize_for_storage

    def tracked(graph):
        count_work("normalizations")
        return normalize(graph)

    monkeypatch.setattr(KnowledgeGraph, "normalize_for_storage", tracked)
    for key in ("GCP_CREDENTIALS_JSON", "GOOGLE_CREDENTIALS_JSON"):
        monkeypatch.delenv(key, raising=False)
    repo = Repo(tmp_path / "shop")
    repo.write("cart.py", "def total(): return 42\n")
    # Four more files, so the one-file edit below is 20% of the repo: above 30% an incremental build goes full (D-13).
    for name in ("orders", "products", "checkout", "pricing"):
        repo.write(f"{name}.py", f"def {name}_count(): return 0\n")
    repo.commit("add cart")
    runner = CliRunner()
    args = ["build", "--repo", str(repo.path), "--db", str(tmp_path / "index/graph.db")]
    for mode in ("fallback", "incremental", "full", "noop"):
        if mode == "incremental":
            # A real one-file change: an unchanged repo takes the no-op fast path and never reaches the writers.
            repo.write("cart.py", "def total(): return 43\n")
            repo.commit("edit cart")
        path = tmp_path / f"{mode}.json"
        t = time.process_time()  # what it works, not how long the machine lets it wait
        res = runner.invoke(cli, args + ([] if mode == "full" else ["--incremental"]) + ["--profile", str(path)])
        worked = time.process_time() - t
        assert res.exit_code == 0, (res.output, res.exception)
        report = json.loads(path.read_text())
        assert report["success"] and report["mode"] == mode
        assert report["wall_s"] == pytest.approx(sum(s["wall_s"] for s in report["stages"]))
        assert report["peak_rss_bytes"] is None or report["peak_rss_bytes"] > 0
        stages = {s["stage"] for s in report["stages"]}
        passes = [(s["stage"], s["work"]["normalizations"]) for s in report["stages"] if "normalizations" in s.get("work", {})]
        assert passes == ([] if mode == "noop" else [("layer2_prep", 1), ("storage_prep", 1)])
        if mode == "noop":
            # Nothing changed since the full build: the manifest/commit checks are all that runs.
            assert stages <= {"setup", "read_cache"}, stages
            assert worked < 1.0, worked
            continue
        assert {"database", "search_index"} <= stages
        if mode != "incremental":
            assert {"walk", "parse", "resolve_imports", "trace_calls", "dead_code", "communities"} <= stages


def test_failed_build_is_reported_without_overwriting_previous_profile(tmp_path):
    path = tmp_path / "failure.json"
    args = ["build", "--repo", str(tmp_path), "--profile", str(path)]
    assert CliRunner().invoke(cli, args).exit_code != 0
    before = path.read_bytes()
    assert not json.loads(before)["success"]
    assert CliRunner().invoke(cli, args).exit_code != 0
    assert path.read_bytes() == before
