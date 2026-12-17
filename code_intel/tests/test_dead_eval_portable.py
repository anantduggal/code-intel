"""The dead-code oracle harness runs on the Mac and on the Linux worker: long runs go to background priority on both."""

from __future__ import annotations

import pytest

from eval.dead import fixtures


def test_background_uses_taskpolicy_where_it_exists(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fixtures.shutil, "which", lambda name: f"/usr/sbin/{name}")
    assert fixtures.background(["python", "x.py"]) == ["taskpolicy", "-c", "background", "python", "x.py"]


def test_background_falls_back_to_nice_without_taskpolicy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fixtures.shutil, "which", lambda name: None)
    assert fixtures.background(["python", "x.py"]) == ["nice", "-n", "10", "python", "x.py"]
