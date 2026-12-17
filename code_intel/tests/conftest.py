"""Shared test fixtures.

Hermetic git: tests that shell out to git must not depend on the developer's
global or system git config (signing, hooks, includes, an unreadable
``~/.gitconfig``). Every test runs with an empty global config, no system
config and a fixed neutral identity.
"""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

HERMETIC_GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "Test User",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test User",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_TERMINAL_PROMPT": "0",
}


@pytest.fixture(autouse=True, scope="session")
def _hermetic_git_env() -> Iterator[None]:
    saved = {k: os.environ.get(k) for k in HERMETIC_GIT_ENV}
    os.environ.update(HERMETIC_GIT_ENV)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class GitRepo:
    """A throwaway git repository for tests: write files, commit, read HEAD."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True, exist_ok=True)
        self.git("init", "-q", "-b", "main")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args], cwd=self.path, check=True, capture_output=True, text=True
        ).stdout.strip()

    def write(self, rel: str, text: str) -> Path:
        p = self.path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def remove(self, rel: str) -> None:
        self.git("rm", "-q", rel)

    def move(self, src: str, dst: str) -> None:
        (self.path / dst).parent.mkdir(parents=True, exist_ok=True)
        self.git("mv", src, dst)

    def commit(self, message: str, date: str | None = None) -> str:
        """Commit every change; ``date`` (ISO 8601) sets the author and committer dates, for history tests."""
        self.git("add", "-A")
        dated = {"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date} if date else {}
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", message], cwd=self.path, check=True,
                       capture_output=True, env={**os.environ, **dated})
        return self.head()

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")


@pytest.fixture
def git_repo(tmp_path: Path) -> Callable[[str], GitRepo]:
    """Factory: ``git_repo("name")`` creates an initialised repo under tmp_path."""

    def make(name: str = "repo") -> GitRepo:
        return GitRepo(tmp_path / name)

    return make
