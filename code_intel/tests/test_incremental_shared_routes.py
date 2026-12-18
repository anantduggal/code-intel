"""A route shared by handlers in separate files survives scoped invalidation."""

from pathlib import Path

import pytest

from code_intel.constants import EdgeType
from code_intel.tests.differential import Repo, run_replay


@pytest.mark.parametrize("changed", ["alpha.py", "beta.py"])
def test_edit_then_remove_one_of_two_registrations(tmp_path: Path, changed: str) -> None:
    declaration = 'from temporalio import activity\n\nclass Worker:\n    @activity.defn(name="charge")\n    def run(self): return 1\n'

    # The replay of alpha for charge must leave the later owner of ship alone.
    other = declaration.replace("charge", "ship").replace("Worker", "Shipper")

    def register(repo: Repo) -> None:
        repo.write("alpha.py", declaration + other)
        repo.write("zeta.py", other)
        repo.write("beta.py", declaration)

    def edit(repo: Repo) -> None:
        repo.write(changed, declaration.replace("return 1", "return 2") + (other if changed == "alpha.py" else ""))

    def unregister(repo: Repo) -> None:
        repo.write(changed, "class Worker:\n    def run(self): return 2\n")

    steps = run_replay(tmp_path, [("register", register), ("edit", edit), ("unregister", unregister)])
    for step, count in zip(steps, (2, 2, 1), strict=True):
        assert step.incremental_path_taken
        assert len(step.incremental.get_edges(EdgeType.ROUTES_TO, "activity:charge")) == count
        assert not step.strict
        assert not step.db_diff
        assert not any(step.incremental_search.diff(step.full_search).values())
