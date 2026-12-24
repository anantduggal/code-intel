"""The skylos-groundtruth arms were renamed on 2026-12-16 (ci-lane -> code-intel); runs cached under the old names,
such as a HELD-OUT run that may never be repeated, must still score under the new ones."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval.dead import groundtruth, tools

pytestmark = pytest.mark.measuring


def _cache(runs: Path, rnd: str, name: str, digest_key: str) -> None:
    out = runs / rnd
    out.mkdir(parents=True)
    meta = {"version": "code-intel e7b8c707c5", digest_key: "d1"}
    (out / f"{name}.runs.json").write_text(json.dumps({"meta": meta, "repos": {"r1": {"status": "ok"}}}))
    row = {"tool": name, "round": rnd, "repo": "r1", "file": "a.py", "line": 3, "symbol": "f", "kind": "function"}
    (out / f"{name}.jsonl").write_text(json.dumps(row) + "\n")


def test_a_run_cached_under_the_old_arm_name_loads_under_the_new_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(groundtruth, "RUNS", tmp_path)
    monkeypatch.setattr(groundtruth, "tree_digest", lambda: "d2")
    _cache(tmp_path, "py-2026-12-r3", "ci-lane", "lane_digest")
    rnd = groundtruth.Round("py-2026-12-r3", [], [])
    runs = groundtruth.load_runs(rnd, "code-intel")
    assert runs is not None and runs["r1"].status == "ok"
    assert [(f.tool, f.file, f.line) for f in runs["r1"].findings] == [("code-intel", "a.py", 3)]
    assert groundtruth.run_versions(rnd, "code-intel") == "code-intel e7b8c707c5"
    assert "code-intel ran at tree digest d1" in capsys.readouterr().err
    assert groundtruth.load_runs(rnd, "code-intel+unreachable") is None


def test_a_run_under_the_new_name_wins_and_old_names_still_select_arms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(groundtruth, "RUNS", tmp_path)
    monkeypatch.setattr(groundtruth, "tree_digest", lambda: "d1")
    _cache(tmp_path, "py-2026-12", "code-intel", "tree_digest")
    (tmp_path / "py-2026-12" / "ci-lane.runs.json").write_text("not read")
    rnd = groundtruth.Round("py-2026-12", [], [])
    assert groundtruth.load_runs(rnd, "code-intel") is not None
    assert groundtruth._arm_names("skylos,ci-lane,ci-lane+unreachable") == [
        "skylos",
        "code-intel",
        "code-intel+unreachable",
    ]


def test_the_oracles_read_results_cached_under_the_old_tool_names(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tools, "WORK", tmp_path)
    (tmp_path / "flags").mkdir()
    flag = {"tool": "ci-main", "key": "a.py::f", "file": "a.py", "line": 1, "name": "f", "kind": "function"}
    (tmp_path / "flags" / "click@1.ci-main.json").write_text(json.dumps([{**flag, "tier": "confirmed", "reason": ""}]))
    cached = tools.flags_cache("click@1", "code-intel-main")
    assert cached.name == "click@1.ci-main.json"
    assert [f.tool for f in tools.load_flags(cached, "code-intel-main")] == ["code-intel-main"]
    assert tools.flags_cache("click@1", "code-intel-base").name == "click@1.code-intel-base.json"  # nothing cached
    old = {"ci-lane": {"tier": "confirmed"}, "vulture-60": {"tier": None}, "code-intel-now": {"tier": "x"}}
    assert tools.current_names({**old, "ci-now": {"tier": "old"}}) == {
        "code-intel": {"tier": "confirmed"},
        "code-intel-now": {"tier": "x"},
        "vulture-60": {"tier": None},
    }
