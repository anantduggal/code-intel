"""Where the repository begins that somebody stands in, and where its graph lies. Every command asks this first: import nothing heavy."""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import subprocess
import tomllib
from collections.abc import Iterator
from pathlib import Path

import click
from click.core import ParameterSource

from code_intel.agent.hook_settings import old_hook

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


def git_env() -> dict[str, str]:
    """The environment without what git sets for a hook: which repository it runs for, how to read names, where git's own programs are, what
    was typed, and the settings of that one command (``git -c``)."""
    place = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_PREFIX")
    command = ("GIT_EXEC_PATH", "GIT_REFLOG_ACTION", "GIT_CONFIG_PARAMETERS")
    return {k: v for k, v in os.environ.items() if k not in place + command and not k.endswith("_PATHSPECS")}


@contextlib.contextmanager
def as_outside_a_hook() -> Iterator[None]:
    """Until it ends, the environment is that of :func:`git_env`, as for who asks later. For a program that does one thing at a time."""
    outside = git_env()
    of_the_hook = {name: os.environ.pop(name) for name in [*os.environ] if name not in outside}
    try:
        yield
    finally:
        os.environ.update(of_the_hook)


def repository_of(folder: Path) -> Path:
    """What a command typed in *folder* is about: the nearest folder at or above it whose ``.code-intel.toml`` lists ``[[repos]]``, else
    the top of its repository; *folder* itself where there is none."""
    try:
        top = top_of(folder)
    except ValueError:
        return folder
    return next((f for f in _up_to(top, folder) if _lists_repositories(f)), top)


def graph_of(folder: Path, repository: Path) -> Path:
    """The nearest graph at or above *folder*, up to the *repository*'s own."""
    return next((f for f in _up_to(repository, folder) if _has_graph(f)), repository) / DEFAULT_DB


def _up_to(top: Path, folder: Path) -> list[Path]:
    return [f for f in (folder, *folder.parents) if f.is_relative_to(top)]


def _lists_repositories(folder: Path) -> bool:
    if not (folder / CONFIG_FILENAME).is_file():
        return False
    from code_intel.repo_config import find_config  # not at the top: it loads the walk of a repository, which most commands do without

    try:
        return (config := find_config(folder)) is not None and "repos" in tomllib.loads(config.read_text())
    except (OSError, ValueError):
        return True  # the build says what is wrong with it


def _has_graph(folder: Path) -> bool:
    return (folder / DEFAULT_DB).exists() or (folder / DEFAULT_DB).with_name("CURRENT").exists()


def not_of(repository: Path, db: str | Path) -> str:
    """'' when the graph at *db* can be the *repository*'s, else the one that it says it is of. A checkout that was moved, copied or cloned
    and a second worktree are the same project: git says so, and it is asked only where the recorded path is another one."""
    from code_intel.freshness.revisions import graph_dir  # not at the top: a command without a graph does without

    try:
        manifest = json.loads((graph_dir(db) / "manifest.json").read_text())
    except (OSError, ValueError):
        return ""
    recorded, commit = manifest.get("repo_root"), manifest.get("be_commit_sha")
    if not recorded or Path(recorded) == repository.resolve():
        return ""
    if not (Path(recorded) / ".git").exists():  # gone, or a folder that lists several: a copy of it lists them, too
        return recorded if _lists_repositories(Path(recorded)) and not _lists_repositories(repository) else ""
    if commit and has_commit(repository, commit):
        return ""
    here, there = (_first_commits(folder) for folder in (repository, Path(recorded)))
    return recorded if here and there and not here & there else ""


def has_commit(repository: Path, commit: str) -> bool:
    """Whether git has the *commit* there: what names it is of this project."""
    return _git(repository, "cat-file", "-e", f"{commit}^{{commit}}") is not None


def _first_commits(folder: Path) -> set[str]:
    """Those of its history; none where git does not have all of it."""
    if (_git(folder, "rev-parse", "--is-shallow-repository") or "").strip() != "false":
        return set()
    return set((_git(folder, "rev-list", "--max-parents=0", "HEAD") or "").split())


def _git(folder: Path, *args: str) -> str | None:
    try:
        res = subprocess.run(["git", *args], cwd=folder, env=git_env(), capture_output=True, check=False, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout if res.returncode == 0 else None


def how_to_build(db: str | Path, repository: Path | None = None) -> str:
    """What to type for a graph at *db*, as short as it is true: the place of a repository's own graph needs no ``--db``, and the
    repository one stands in no ``--repo``. Without a *repository* the place says it."""
    place = Path(db).absolute()
    repository = repository or (place.parent.parent if place.parent.name == Path(DEFAULT_DB).parent.name else None)
    its_own = repository is not None and place == repository.absolute() / DEFAULT_DB
    repo = "" if repository == repository_of(Path.cwd()) else f" --repo {shlex.quote(str(repository))}" if repository else " --repo <repo>"
    return f"code-intel build{repo}" + ("" if its_own else f" --db {shlex.quote(str(db))}")


def refuse_another(repository: Path, db: str | Path, build: str, *, by_repo: bool = False) -> None:
    """Stop where the graph at *db* says that it is of another project than the *repository*. *build*: what to type then; *by_repo*:
    ``--repo`` says that the other one is meant, else a typed ``--db``."""
    if other := not_of(repository, db):
        meant = f"--repo {shlex.quote(other)}" if by_repo else f"--db {shlex.quote(str(db))}"
        raise click.ClickException(
            f"the graph in {Path(db).parent} is of another repository, {other}, not of {repository}.\n"
            f"  Next: {build}, or say that the other one is meant: {meant}"
        )


class CodeName(click.types.StringParamType):
    """The type of a parameter that names code in the graph: a symbol, a file, a node. A file typed for it is the one that lies in the
    folder one stands in (:func:`as_meant`). A range of commits, a name or a text has another type and stays as it is typed.
    *folders*: a folder can be meant, too."""

    def __init__(self, *, folders: bool = False) -> None:
        self.folders = folders


CODE, CODE_OR_FOLDER = CodeName(), CodeName(folders=True)


ANY_GRAPH = "code_intel.any_graph"  # where the command group keeps, for the command that it calls, whether any graph will do


def graph_meant(folder: Path, *, any_graph: bool = False, by_repo: bool = False) -> tuple[Path, Path]:
    """The repository that *folder* is in, and the nearest graph in it. The one place that chooses them, for the commands and the MCP
    server. A graph that says it is of another project is refused, but for *any_graph*."""
    repository = repository_of(folder)
    db = graph_of(folder, repository)
    if not any_graph:
        refuse_another(repository, db, "code-intel build" if folder == Path.cwd() else how_to_build(db, repository), by_repo=by_repo)
    return repository, db


def owner_of(db: Path) -> Path | None:
    """The repository that a graph is of which ``--db`` names: the one in which it lies, unless it says that it is of another project; for
    one that lies in none what it says. None when nobody says it."""
    from code_intel.freshness.revisions import graph_dir  # not at the top: a command without a graph does without

    folder = Path(os.path.abspath(db)).parent
    try:
        top_of(folder)
    except ValueError:  # in no repository
        with contextlib.suppress(OSError, ValueError):
            recorded = json.loads((graph_dir(db) / "manifest.json").read_text()).get("repo_root")
            return Path(recorded) if recorded and Path(recorded).is_dir() else None
        return None
    lies_in = repository_of(folder)
    return Path(other) if (other := not_of(lies_in, db)) else lies_in


def as_meant(ctx: click.Context) -> dict[str, object]:
    """What the parameters of a command mean from where one stands, those that mean something else than they say. It is worked out when all
    of them are read, so their order does not matter. First the repository: the one that ``--repo`` names, else the one that a typed graph
    is of, else that of the folder; then its graph; then the names that are files here, if here is in that repository."""
    any_graph, given, source = ctx.meta.get(ANY_GRAPH), ctx.params, ctx.get_parameter_source
    if any_graph is None or not given.keys() & {"repo", "db"}:
        return {}
    here = Path.cwd()
    # a command that reads the environment says so where it declares the option
    named = source("repo") in (ParameterSource.COMMANDLINE, ParameterSource.ENVIRONMENT)
    folder = Path(str(given["repo"])).resolve() if named else here
    out: dict[str, object] = {}
    if "db" in given and source("db") is ParameterSource.DEFAULT:
        repository, db = graph_meant(folder, any_graph=any_graph)
        if db != here / DEFAULT_DB:
            out["db"] = str(db)
    else:  # where any graph will do, ``--db`` is where one goes and says nothing about the repository
        typed = None if named or any_graph or "db" not in given else owner_of(Path(str(given["db"])))
        repository = typed or repository_of(folder)
    if ctx.info_name != "setup" and old_hook(repository):
        click.echo("To include shell searches, run code-intel setup --agents claude --grep-hook --no-mcp in the project.", err=True)
    if not named and str(given.get("repo")) == "." and repository != here:
        out["repo"] = type(given["repo"])(repository)
    if repository_of(here) == repository:
        for param in ctx.command.params:
            if isinstance(param.type, CodeName) and (value := given[str(param.name)]):
                words = [_from_here(here, repository, w, param.type.folders) for w in (value if isinstance(value, tuple) else (value,))]
                out[str(param.name)] = tuple(words) if isinstance(value, tuple) else words[0]
    return out


def _from_here(here: Path, repository: Path, word: str, folders: bool) -> str:
    """A file that lies in the folder *here* (``routes.py``, ``../cart.py:12``), as the graph names it: from the top of the *repository*. What
    does not lie there stays as it is: a symbol, or a name of the graph's. A bare word without a suffix can be a symbol (``build``)."""
    name, colon, rest = word.partition(":")
    there = Path(os.path.normpath(here / name))
    try:
        lies_here = there.exists() if folders else there.is_file() and ("/" in name or "." in name)
        if not name or not lies_here or not there.is_relative_to(repository):
            return word
    except (OSError, ValueError):  # too long for a file's name, or with a character that none can have
        return word
    inside = there.relative_to(repository).as_posix()
    return inside + colon + rest if inside != "." else ""
