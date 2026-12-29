"""``from helper import tool`` in ``scripts/run.py`` is ``scripts/helper.py``: Python looks for a file's imports in the
folder of the script, or in the one that holds the outermost package the file is in."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import INITIAL_FILES, Repo, run_replay
from code_intel.tests.graph_fixture import build_python_graph

TOOL = "def tool(): ...\n"


def _tools(root: Path, files: dict[str, str], user: str) -> dict[str, float]:
    graph = build_python_graph(root, files, dead_code=False)
    calls = graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"{user}:use:Function")
    return {e.target_id.split(":")[0]: e.confidence for e in calls if e.target_id.endswith(":tool:Function")}


@pytest.mark.parametrize(
    ("user", "imported", "beside"),
    [
        ("scripts/run.py", "from helper import tool", {"scripts/helper.py": TOOL}),
        ("scripts/run.py", "from helper import *", {"scripts/helper.py": TOOL}),
        ("scripts/run.py", "import helper\nfrom helper import tool", {"scripts/helper.py": TOOL, "helper.py": TOOL}),
        ("tests/unit/test_a.py", "from kit.deep import tool", {"tests/unit/kit/__init__.py": "", "tests/unit/kit/deep.py": TOOL}),
        (
            "services/shop/app/main.py",
            "from app.tax import tool",
            {"services/shop/app/__init__.py": "", "services/shop/app/tax.py": TOOL, "app/__init__.py": "", "app/tax.py": TOOL},
        ),
        (
            "libs/shop/python/shop/a/b.py",
            "from shop.tax import tool",
            {"libs/shop/python/shop/__init__.py": "", "libs/shop/python/shop/a/__init__.py": "", "libs/shop/python/shop/tax.py": TOOL},
        ),
    ],
)
def test_the_file_beside_is_the_one_imported(tmp_path: Path, user: str, imported: str, beside: dict[str, str]) -> None:
    files = {**beside, user: f"{imported}\n\n\ndef use():\n    tool()\n"}
    nearest = max((path for path, text in beside.items() if text), key=len)
    assert _tools(tmp_path, files, user) == {nearest: 1.0}


@pytest.mark.parametrize(
    ("user", "module", "files"),
    [
        ("shop/cache.py", "redis", {"shop/__init__.py": "", "shop/redis.py": TOOL}),  # a package's own redis is ``shop.redis``
        ("scripts/run.py", "logging", {"scripts/logging.py": TOOL}),  # which one it is depends on how the script is started
    ],
)
def test_no_file_that_python_may_not_take(tmp_path: Path, user: str, module: str, files: dict[str, str]) -> None:
    assert _tools(tmp_path, {**files, user: f"from {module} import tool\n\n\ndef use():\n    tool()\n"}, user) == {}


def test_a_script_in_a_hidden_folder_takes_and_tracks_the_module_beside_it(tmp_path: Path) -> None:
    script, sibling = ".github/scripts/run.py", ".github/scripts/helper.py"
    source = "from helper import tool\n\ndef use():\n    return tool()\n"
    leaf = source + "\nif __name__ == '__main__':\n    print(use())\n"

    def run(repo: Repo) -> str:
        return subprocess.check_output(
            [sys.executable, "-B", str(repo.path / script)],
            cwd=repo.path,
            env={**os.environ, "PYTHONPATH": str(repo.path)},
            text=True,
        ).strip()

    def install(repo: Repo) -> None:
        repo.write(sibling, "def tool():\n    return 'beside'\n")
        assert run(repo) == "beside"

    def remove(repo: Repo) -> None:
        (repo.path / sibling).unlink()
        assert run(repo) == "root"

    steps = run_replay(
        tmp_path,
        [("add sibling", install), ("remove sibling", remove), ("restore sibling", install)],
        initial_files={**INITIAL_FILES, script: leaf, "root.py": source, "helper.py": "def tool():\n    return 'root'\n"},
    )
    for step, expected in zip(steps, (sibling, "helper.py", sibling), strict=True):
        for graph in (step.full, step.incremental):
            edge = {call.target_id for call in graph.get_edges(edge_type=EdgeType.CALLS, source_id=f"{script}:use:Function")}
            assert edge == {f"{expected}:tool:Function"}, (step.name, edge)
            root = {call.target_id for call in graph.get_edges(edge_type=EdgeType.CALLS, source_id="root.py:use:Function")}
            assert root == {"helper.py:tool:Function"}
        assert step.incremental_path_taken and not step.db_diff and not step.strict
