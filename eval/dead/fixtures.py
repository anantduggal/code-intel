"""Pinned public fixtures for the dead-code oracles, and where their checkouts and environments live.

Nothing here imports code_intel: the oracles must never grade with code-intel's own graph.

Layout (override the root with DEAD_EVAL_HOME):
    $DEAD_EVAL_HOME/ext/<repo>          pristine checkout at the pinned sha (git worktree; separate git dir)
    $DEAD_EVAL_HOME/venvs/<repo>        the fixture's test environment (deps only; the package under test is
                                        imported from the copy via PYTHONPATH, so a deletion is what gets tested)
    $DEAD_EVAL_HOME/venvs/oracle        vulture, jedi, pyflakes
    $DEAD_EVAL_HOME/work/               temp copies, graph DBs, results
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path

HOME = Path(os.environ.get("DEAD_EVAL_HOME", Path(__file__).resolve().parents[3]))


@dataclass(frozen=True)
class Fixture:
    name: str
    url: str
    tag: str
    sha: str
    kind: str  # "library" (public API counts as a use) or "application"
    packages: tuple[str, ...]  # repo-relative package dirs whose modules are imported by the oracle
    pythonpath: tuple[str, ...]  # repo-relative entries for PYTHONPATH
    tests: str  # repo-relative test dir
    runner: str = "pytest"  # "pytest" or "django"
    # vulture scans these (repo-relative); tests included so a test use counts as a use, as vulture users run it
    vulture_paths: tuple[str, ...] = (".",)
    exclude: tuple[str, ...] = field(default=(".venv", "build", "dist", "node_modules"))

    @property
    def checkout(self) -> Path:
        return HOME / "ext" / self.name

    @property
    def python(self) -> Path:
        return HOME / "venvs" / self.name / "bin" / "python"


FIXTURES: dict[str, Fixture] = {
    "click": Fixture(
        name="click",
        url="https://github.com/pallets/click",
        tag="8.1.8",
        sha="934813e",
        kind="library",
        packages=("src/click",),
        pythonpath=("src",),
        tests="tests",
    ),
    "rich": Fixture(
        name="rich",
        url="https://github.com/Textualize/rich",
        tag="v13.9.4",
        sha="43d3b04",
        kind="library",
        packages=("rich",),
        pythonpath=(".",),
        tests="tests",
    ),
    "flask": Fixture(
        name="flask",
        url="https://github.com/pallets/flask",
        tag="3.1.0",
        sha="ab81496",
        kind="library",
        packages=("src/flask",),
        pythonpath=("src",),
        tests="tests",
    ),
    "django": Fixture(
        name="django",
        url="https://github.com/django/django",
        tag="5.1.4",
        sha="2d4add1",
        kind="library",
        packages=("django",),
        pythonpath=(".",),
        tests="tests",
        runner="django",
    ),
    "code-intel": Fixture(
        name="code-intel",
        url=".",
        tag="main",
        sha="81a8c9a",
        kind="application",
        packages=("code_intel", "pipeline", "search"),
        pythonpath=(".",),
        tests="code_intel/tests",
    ),
}


def git_env() -> dict[str, str]:
    """The environment for every git call: no user/global config (the sandbox denies ~/.gitconfig, and a user's
    aliases or hooks must not change what the oracle sees)."""
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    return env


def background(cmd: list[str]) -> list[str]:
    """*cmd* at background priority, so a long oracle run yields to interactive work: ``taskpolicy -c background`` on
    macOS, ``nice -n 10`` elsewhere (the Linux worker has no taskpolicy)."""
    if shutil.which("taskpolicy"):
        return ["taskpolicy", "-c", "background", *cmd]
    return ["nice", "-n", "10", *cmd]


ORACLE_PYTHON = HOME / "venvs" / "oracle" / "bin" / "python"
WORK = HOME / "work"
