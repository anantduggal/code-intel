"""An unchanged Python consumer keeps its definitions while its dependencies are resolved again."""

from pathlib import Path
from unittest.mock import patch

import pytest

from code_intel.tests.differential import INITIAL_FILES, Repo, run_replay
from pipeline.parser import parse_repo


@pytest.mark.parametrize("edit", ["body", "rename"])
def test_many_consumers_do_not_force_a_rebuild_or_a_second_parse(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, edit: str) -> None:
    path = "shop/core/base.py"

    def change_base(repo: Repo) -> None:
        old, new = ("return True", "return 123") if edit == "body" else ("BaseModel", "Renamed")
        repo.write(path, INITIAL_FILES[path].replace(old, new))

    # Several unchanged modules inherit BaseModel. One changed source fits the parse budget.
    monkeypatch.setattr("code_intel.freshness.refresh.MAX_CASCADE_FILES", 1)
    with patch("code_intel.freshness.refresh.parse_repo", wraps=parse_repo) as parse:
        (step,) = run_replay(tmp_path, [("edit_base", change_base)])
    assert step.incremental_path_taken
    parse.assert_called_once()
    assert parse.call_args.kwargs["changed_files"] == {path}
    assert not step.strict
    assert not step.db_diff
    assert not any(step.incremental_search.diff(step.full_search).values())
