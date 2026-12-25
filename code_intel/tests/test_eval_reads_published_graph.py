"""The eval scripts that take ``--db`` read the graph a build publishes.

``code-intel build --db <state>/graph.db`` publishes the database as ``<state>/graphs/<revision>/graph.db``. A script
that opens the bare path read-only finds no database there, so every number it gives is lost (eval/doc_numbers.py
stopped at the first one).
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.tests.hermetic_git import GIT_SETTINGS
from eval import dogfood
from eval.retrieval.queries import load_graph

pytestmark = pytest.mark.measuring

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def published(tmp_path: Path) -> tuple[Path, Path]:
    """A one-file repository, and the --db path a build published its graph under."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "app.py").write_text("def used():\n    return 1\n\n\ndef unused():\n    return 2\n\n\nused()\n")
    env = {**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS, "GIT_CONFIG_NOSYSTEM": "1"}
    for args in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "s"]):
        subprocess.run(["git", *args], cwd=repo, check=True, env=env)
    db = tmp_path / "state" / "graph.db"
    built = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert built.exit_code == 0, built.output
    assert not db.exists()  # the database is under state/graphs/<revision>/, which is the point
    return repo, db


@pytest.mark.parametrize(
    "argv",
    [
        ["eval/score_labels.py", "--db", "{db}", "--repo", "click", "--json"],
        ["eval/jedi_calls.py", "edges", "--db", "{db}", "--src", "{repo}"],
    ],
    ids=["score_labels", "jedi_calls"],
)
def test_an_eval_script_reads_the_graph_a_build_published(published: tuple[Path, Path], argv: list[str]) -> None:
    if "jedi_calls" in argv[0]:
        pytest.importorskip("jedi")
    repo, db = published
    cmd = [sys.executable, *(a.format(db=db, repo=repo) for a in argv)]
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    done = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, env=env, timeout=300, check=False)
    assert done.returncode == 0, done.stderr[-2000:]


def test_the_loaders_given_the_state_directory_read_the_newest_revision(published: tuple[Path, Path]) -> None:
    repo, db = published
    (repo / "app.py").write_text((repo / "app.py").read_text() + "\n\ndef pay():\n    return used()\n")
    built = CliRunner().invoke(cli, ["build", "--repo", str(repo), "--db", str(db)])
    assert built.exit_code == 0, built.output
    for graph in (load_graph(db.parent), dogfood._load(db)):
        assert any(n.name == "pay" for n in graph.iter_nodes())  # only the second revision has it
