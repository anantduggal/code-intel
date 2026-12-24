"""eval/review/seeded.py with ``--per-kind 0``: a clean-commits-only run (false alarms on real merged commits) prints its
table and keeps its results file, though it seeds nothing."""

from __future__ import annotations

import json

import pytest

from eval.review import seeded

pytestmark = pytest.mark.measuring


def clean(sha, *severities):
    return seeded.CaseResult(sha, "clean", None, [], [{"rule": "r", "severity": s} for s in severities])


def test_a_clean_only_run_writes_its_results_and_prints_its_table(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(seeded, "run_seeded", lambda *a, **k: [])
    monkeypatch.setattr(seeded, "run_clean", lambda *a, **k: [clean("a1", "warning"), clean("b2")])
    monkeypatch.setattr(seeded, "resolve_ref", lambda repo, ref: "0123456789abcdef")
    out = tmp_path / "res" / "own.json"
    assert seeded.main(["--repo", str(tmp_path), "--per-kind", "0", "--clean", "2", "--out", str(out)]) == 0
    data = json.loads(out.read_text())
    assert data["summary"]["seeded"]["recall"] is None and data["summary"]["clean"]["warnings"] == 1
    assert "| **all seeded** | 0 | 0 | **-** |" in capsys.readouterr().out
    assert seeded.main(["--repo", str(tmp_path), "--report", str(out)]) == 0
    assert "Clean merged commits: 2" in capsys.readouterr().out
