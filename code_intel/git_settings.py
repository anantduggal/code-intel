"""The git settings that code-intel needs, for every git that a command or the MCP server starts.

git prints for people, as each has set it up, and code-intel reads what it prints. git also starts programs that a project
names, and writes into the project while it only looks: ``git status`` stores the index again. A question does neither. The
settings go through git's own ``GIT_CONFIG_COUNT`` variables (git-config(1)), which count above every file, so no single
call has to remember them. All other settings stay the user's: which files to ignore, which credentials to use.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path

SETTINGS = {
    "log.showSignature": "false",  # ``git log`` and ``git show`` print the check of a signed commit into their --format
    "core.fsmonitor": "false",  # a program that git asks which files changed
}
#: No lock but for a command that writes: a question must not make the user's own ``git add`` fail at ``.git/index.lock``.
NO_LOCKS = {"GIT_OPTIONAL_LOCKS": "0"}
#: For what a question asks of git. In a clone that was made without its files or trees (``--filter``) git goes to the net for what it has
#: not got; with this it fails instead. A git before 2.44 does not know it and goes on fetching.
NO_NET = {"GIT_NO_LAZY_FETCH": "1"}
_NO_FILTER = {"clean": "", "process": "", "required": "false"}


def without_filters(folder: Path) -> dict[str, str]:
    """The environment in which git takes each file as it lies there. Else it starts the program that the settings for ``folder`` name for
    some of them (git-lfs), only to say whether one is edited; without it such a file counts as edited."""
    listed = ["git", "config", "--null", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$"]
    said = subprocess.run(listed, cwd=folder, capture_output=True, check=False).stdout
    filters = {key.rpartition(".")[0] for key in os.fsdecode(said).split("\0") if key}
    return {**os.environ, **_more({f"{of}.{key}": value for of in filters for key, value in _NO_FILTER.items()})}


@contextmanager
def without_writing(folder: str | Path, kept: Path | None = None) -> Iterator[dict[str, str]]:
    """The environment for a ``git diff`` of the open files, which stores the index again whatever it is told about locks, and then runs a
    hook: it works on a copy of the index, which goes when this ends. A filter (git-lfs) runs all the same, for only it can say whether a
    file that was touched is another one. With *kept*, a copy of them, git takes the open files as they are there."""

    def said(*what: str) -> str:
        return os.fsdecode(subprocess.run(["git", "rev-parse", *what], cwd=folder, capture_output=True, check=False).stdout).removesuffix(
            "\n"
        )

    ours = _more({"core.hooksPath": os.devnull, "core.splitIndex": "false"} | ({"core.fileMode": "false"} if kept else {}))
    if kept:
        ours |= {"GIT_DIR": said("--absolute-git-dir"), "GIT_WORK_TREE": str(kept)}
    with tempfile.TemporaryDirectory(prefix="code-intel-index-") as temp:
        index = Path(folder, said("--git-path", "index"))
        if index.is_file():
            ours["GIT_INDEX_FILE"] = str(shutil.copy2(index, temp))  # with its time: git reads a file again that changed in that moment
        yield {**os.environ, **ours}


def _more(settings: Mapping[str, str]) -> dict[str, str]:
    """The variables that give git these settings after those that the environment has already."""
    given = int(os.environ.get("GIT_CONFIG_COUNT") or 0)
    more = {"GIT_CONFIG_COUNT": str(given + len(settings))}
    for n, (key, value) in enumerate(settings.items(), given):
        more |= {f"GIT_CONFIG_KEY_{n}": key, f"GIT_CONFIG_VALUE_{n}": value}
    return more


@contextmanager
def with_variables(ours: Mapping[str, str]) -> Iterator[None]:
    """Until it ends, the environment has these variables, too. For a program that does one thing at a time."""
    before = {name: os.environ.get(name) for name in ours}
    os.environ.update(ours)
    try:
        yield
    finally:
        for name, value in before.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def for_reading() -> AbstractContextManager[None]:
    """Until it ends, git runs with :data:`SETTINGS`, after the settings that the environment already gives it, and with
    :data:`NO_LOCKS`."""
    return with_variables(_more(SETTINGS) | NO_LOCKS)
