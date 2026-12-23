"""Each combination of stored graph changes needs its own format, including parallel branches."""

from __future__ import annotations

import hashlib
import runpy
import shutil
from pathlib import Path

import pytest

import pipeline


def test_format_follows_the_sorted_names_in_the_installed_package(tmp_path: Path) -> None:
    module = tmp_path / "__init__.py"
    shutil.copyfile(pipeline.__file__, module)
    changes = tmp_path / "graph_changes"
    changes.mkdir()

    def load() -> int:
        return runpy.run_path(str(module))["GRAPH_FORMAT"]

    (changes / "README.md").write_text("Documentation only.")
    with pytest.raises(ValueError, match="graph_changes"):
        load()
    first, second = changes / "nodes.txt", changes / "edges.txt"
    first.write_text("Change the stored nodes.")
    left = load()
    first.write_text("A clearer explanation.")
    assert load() == left
    second.write_text("Change the stored edges.")
    both = load()
    first.unlink()
    right = load()
    assert len({left, right, both}) == 3
    first.write_text("Change the stored nodes.")
    assert load() == both


def test_format_uses_all_shipped_change_names() -> None:
    folder = Path(pipeline.__file__).with_name("graph_changes")
    names = sorted(path.name for path in folder.glob("*.txt"))
    assert names
    expected = hashlib.sha256("\0".join(names).encode()).digest()
    assert pipeline.GRAPH_FORMAT == int.from_bytes(expected)
