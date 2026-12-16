"""The tree stays ruff-clean (lint, and format outside the ratchet list in pyproject.toml).

The same checks run as the CI `lint` job; running them here too means a local
`pytest` run (and the merge gate) catches a regression before it reaches CI.
Fix with: ``uv run ruff check --fix . && uv run ruff format <file>``.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _ruff() -> list[str]:
    exe = Path(sys.executable).with_name("ruff")
    if exe.exists():
        return [str(exe)]
    found = shutil.which("ruff")
    if found is None:
        pytest.skip("ruff is not installed (it comes with the dev extra)")
    return [found]


@pytest.mark.parametrize("args", [["check", "--no-cache", "."], ["format", "--check", "--no-cache", "."]], ids=["check", "format"])
def test_ruff(args: list[str]) -> None:
    res = subprocess.run([*_ruff(), *args], cwd=ROOT, capture_output=True, text=True)
    assert res.returncode == 0, f"ruff {args[0]} failed:\n{res.stdout}{res.stderr}"
