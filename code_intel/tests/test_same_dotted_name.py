"""``till.py`` beside ``till/__init__.py``: both define ``shop.till:total``, and Python takes the package's. When one of
them comes, goes or changes, an update has the links of a full build."""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.tests.differential import Repo, run_replay

PACKAGE, MODULE = "shop/till/__init__.py", "shop/till.py"
FILES = {
    "shop/__init__.py": "",
    MODULE: "def total():\n    return 'module'\n",
    "pay.py": "from shop.till import total\n\n\ndef due():\n    return total()\n",
}


def _called(graph: KnowledgeGraph) -> list[str]:
    return [e.target_id.split(":")[0] for e in graph.get_edges(edge_type=EdgeType.CALLS, source_id="pay.py:due:Function")]


def test_an_update_calls_the_one_that_python_takes(tmp_path: Path) -> None:
    def write(path: str, says: str) -> Callable[[Repo], None]:
        return lambda repo: repo.write(path, f"def total():\n    return {says!r}\n")

    def start(repo: Repo) -> None:
        for path, text in FILES.items():
            repo.write(path, text)

    def edit(repo: Repo) -> None:
        for path in (MODULE, "pay.py"):
            repo.write(path, FILES[path] + "\n\nRATE = 1\n")

    def both(repo: Repo) -> None:
        repo.write(MODULE, FILES[MODULE] + "\n\nTAX = 1\n")
        repo.write(PACKAGE, "def total():\n    return 'package'\n")

    ran: list[str] = []

    def then(change: Callable[[Repo], None]) -> Callable[[Repo], None]:
        def step(repo: Repo) -> None:
            change(repo)
            asked = [sys.executable, "-B", "-c", "import pay; print(pay.due())"]
            ran.append(subprocess.run(asked, cwd=repo.path, capture_output=True, text=True, check=True).stdout.strip())

        return step

    steps = run_replay(
        tmp_path,
        [
            ("the module", then(start)),
            ("a package of its name", then(write(PACKAGE, "package"))),
            ("the package goes", then(lambda repo: (repo.path / PACKAGE).unlink())),
            ("the package is back, and the module changes with it", then(both)),
            ("that package goes", then(lambda repo: (repo.path / PACKAGE).unlink())),
            ("the package is there again", then(write(PACKAGE, "package"))),
            ("the module and the caller change", then(edit)),
            ("the module goes", then(lambda repo: (repo.path / MODULE).unlink())),
        ],
    )
    files = {"module": MODULE, "package": PACKAGE}
    assert ran == ["module", "package", "module", "package", "module", "package", "package", "package"]
    assert [_called(step.full) for step in steps] == [[files[says]] for says in ran]
    for step in steps[1:]:
        assert step.incremental_path_taken, step.name
        assert _called(step.incremental) == _called(step.full), step.name
