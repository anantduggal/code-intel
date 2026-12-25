"""A test finds a program that asks a model only when it names it (conftest)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from code_intel.tests.conftest import FULL_PATH, MODEL_PROGRAMS, path_without


def test_a_test_finds_no_program_that_asks_a_model():
    assert [name for name in MODEL_PROGRAMS if shutil.which(name)] == []


@pytest.mark.program("codex")
def test_a_test_that_names_a_program_finds_that_one():
    assert shutil.which("codex") == shutil.which("codex", path=FULL_PATH) is not None


def test_what_lies_beside_such_a_program_is_still_found(tmp_path: Path):
    for place, names in (("mixed", ("codex", "tool")), ("other", ("tool", "last"))):
        for name in names:
            (tmp_path / place).mkdir(exist_ok=True)
            (tmp_path / place / name).write_text(f"#!/bin/sh\necho {place}\n")
            (tmp_path / place / name).chmod(0o755)
    (tmp_path / "links").mkdir()
    path = path_without(("codex",), f"{tmp_path}/mixed:{tmp_path}/missing:{tmp_path}/other", tmp_path / "links")
    assert shutil.which("codex", path=path) is None and shutil.which("last", path=path) == f"{tmp_path}/other/last"
    tool = shutil.which("tool", path=path)
    assert tool is not None and subprocess.check_output([tool], text=True) == "mixed\n"


def test_a_folder_that_path_names_twice_is_linked_once(tmp_path: Path):
    (mixed := tmp_path / "mixed").mkdir()
    for name in ("codex", "tool"):
        (mixed / name).touch(0o755)
    (links := tmp_path / "links").mkdir()
    path = path_without(("codex",), f"{mixed}:{tmp_path}:{mixed}", links)
    assert [link.name for link in links.rglob("*") if link.is_symlink()] == ["tool"]
    first, between, again = path.split(":")
    assert first == again != str(mixed) and between == str(tmp_path)
