"""Where the repository begins that somebody stands in, and where its graph lies. Every command asks this first: import nothing heavy."""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import click

DEFAULT_DB = ".code-intel/graph.db"
CONFIG_FILENAME = ".code-intel.toml"


def top_of(folder: Path) -> Path:
    """The top folder of the repository that *folder* is in; ValueError with git's reason when it is in none. A folder with a
    ``.git`` of its own is one, and git is asked for any other."""
    if (folder / ".git").exists():
        return folder
    if not folder.is_dir():
        raise ValueError(f"{folder}: there is no such folder")
    # git gives a hook in a worktree GIT_DIR, and by that alone it takes the folder one stands in for the top
    env = {k: v for k, v in os.environ.items() if k != "GIT_DIR" or "GIT_WORK_TREE" in os.environ}
    argv = ["git", "rev-parse", "--show-toplevel"]
    res = subprocess.run(argv, cwd=folder, env=env, capture_output=True, check=False, text=True, timeout=120)
    if res.returncode:
        raise ValueError(f"{folder}: {res.stderr.strip().removeprefix('fatal: ')}")
    return Path(res.stdout.removesuffix("\n"))


def repository_of(folder: Path) -> Path:
    """What a command typed in *folder* is about: the nearest folder at or above it with a ``.code-intel.toml``, else the top of its
    repository; *folder* itself where there is none."""
    try:
        top = top_of(folder)
    except ValueError:
        return folder
    return next((f for f in _up_to(top, folder) if _has_config(f)), top)


def graph_of(folder: Path, repository: Path) -> Path:
    """The nearest graph at or above *folder*, up to the *repository*'s own."""
    return next((f for f in _up_to(repository, folder) if _has_graph(f)), repository) / DEFAULT_DB


def _up_to(top: Path, folder: Path) -> list[Path]:
    return [f for f in (folder, *folder.parents) if f.is_relative_to(top)]


def _has_config(folder: Path) -> bool:
    if not (folder / CONFIG_FILENAME).is_file():
        return False
    from code_intel.repo_config import find_config  # not at the top: it loads the walk of a repository, which most commands do without

    return find_config(folder) is not None


def _has_graph(folder: Path) -> bool:
    return (folder / DEFAULT_DB).exists() or (folder / DEFAULT_DB).with_name("CURRENT").exists()


@dataclass(frozen=True)
class Here:
    """The folder that a command is typed in, and what it stands for when neither ``--repo`` nor ``--db`` says it."""

    folder: Path
    repository: Path

    def graph(self) -> str | None:
        """The default of ``--db``. Beside a ``--repo`` that is another repository it is what the command itself says."""
        ctx = click.get_current_context()
        if self.is_meant(ctx):
            return str(graph_of(self.folder, self.repository))
        return next((p.default for p in ctx.command.params if p.name == "db" and isinstance(p.default, str)), None)

    def is_meant(self, ctx: click.Context) -> bool:
        named = ctx.params.get("repo") or next((p.value_from_envvar(ctx) for p in ctx.command.params if p.name == "repo"), None)
        return named is None or repository_of(Path(str(named)).resolve()) == self.repository

    def path(self, word: str, *, folders: bool) -> str:
        """A file that is typed as it lies from here (``routes.py``, ``../cart.py:12``), as the graph names it: from the repository's
        top. *folders*: a bare word can be a folder, too. What does not lie here is left as it is: a symbol, or the graph's name."""
        name, colon, rest = word.partition(":")
        there = Path(os.path.normpath(self.folder / name))
        a_path = "/" in name or name in (".", "..") or ("." in name and there.is_file()) or folders
        if not name or not a_path or not there.exists() or not there.is_relative_to(self.repository):
            return word
        named = there.relative_to(self.repository).as_posix()
        return named + colon + rest if named != "." else "" if folders else word
