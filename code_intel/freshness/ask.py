"""A question is answered from the code as it is now: before it, the graph is compared with the files, and updated where they
differ. The comparison reads no file whose stamp is still the one that the build saw."""

from __future__ import annotations

import contextlib
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import ParamSpec, TypeVar

import click
from click.core import ParameterSource

from code_intel.db import GraphStore
from code_intel.freshness.current import git_answers, has_same_inputs, matching_revision, repositories
from code_intel.freshness.options import BuildOptions, project_of
from code_intel.freshness.revisions import (
    DATABASE,
    STATE_DIR,
    LinkedState,
    RevisionStore,
    clone_or_copy,
    graph_dir,
    is_a_copy,
    refuse_links,
    resolve_graph,
    state_dir_of,
    state_of,
)
from code_intel.freshness.unreadable import named
from code_intel.graph import KnowledgeGraph, UnreadableGraph
from pipeline.file_state import stamp
from pipeline.fingerprint import BuildManifest
from pipeline.git_head import worktree_status

P = ParamSpec("P")
R = TypeVar("R")

#: Marks a command that answers from a graph (:func:`from_the_code_as_it_is`).
ASKS = "asks_the_code_as_it_is"
#: What a build writes beside the database, by name: the graph's content, its search indexes (a folder each for their parts) and
#: what it was built from.
_BESIDE = (
    "graph.pickle", "manifest.json", "build_options.json", "hot_graph.json", "symbols.json", "names.json", "neighbours.npz",
    "text_representations.json", "search_manifest.json", "bm25_index.json", "bm25_index.parts", "bm25_body.json", "bm25_body.parts",
    "embedding_index.npy", "embedding_index_doc_ids.json", "embedding_local.npy", "embedding_local_doc_ids.json", "embedding_manifest.json",
)  # fmt: skip
#: So many of the files that cannot be read are told with their line.
_TOLD = 3
#: In the folder of a private graph: the path of its project, or of the graph that it was read from.
_PROJECT_FILE = "PROJECT"


class UpdateFailed(RuntimeError):
    """The graph that a question needs cannot be built, for the reason that this holds."""


def from_the_code_as_it_is(command: Callable[P, R]) -> Callable[P, R]:
    """Decorator for the function of a click command with ``--db``: it gets the database file of a graph that is up to date,
    in the folder of one revision, so all that it reads there is of the same moment."""

    @wraps(command)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        db = kwargs.get("db") or Path(str(kwargs["repo"]), STATE_DIR, DATABASE)
        given = click.get_current_context().get_parameter_source("repo") not in (None, ParameterSource.DEFAULT)
        found = up_to_date(str(db), str(kwargs["repo"]) if given else None)
        kwargs["db"] = str(found if found.exists() else db)  # of a graph that is not there the command speaks as it was typed
        return command(*args, **kwargs)

    setattr(wrapper, ASKS, True)
    return wrapper


def _on_stderr(text: str) -> None:
    click.echo(text, err=True)


def up_to_date(db: str | Path, repo: str | Path | None = None, *, apart: bool = False, tell: Callable[[str], None] = _on_stderr) -> Path:
    """The database file to read for a question on ``db``, once the graph is that of the files as they are now. ``repo`` is where
    the user says that the project is, for a graph whose own project is not found.

    Read as it is, for there is nothing to compare it with: a graph whose project is not on this machine, or one where git gives
    no answer. So is a revision that is named by its own path. Nothing builds these again, so of one that an earlier version wrote
    the content is read (:func:`_in_this_version`). A project without a graph gets its first one here, in a folder of
    the user's own, as nobody asked for one in the project. So does a graph that nothing may be written beside.
    ``apart``: an update runs in a process of its own, for a server, which holds the graph open and lives on. ``tell`` gets a line
    for who asks when a changed file is not in the graph (:func:`~code_intel.freshness.current.waited_for`).
    """
    db = Path(db).absolute()
    if state_dir_of(db) != state_of(db):
        return _in_this_version(db)
    root, options = _origin(db, repo)
    there = resolve_graph(db).exists()
    if root is None or (there and not git_answers(root, *_given(options))):
        return _in_this_version(resolve_graph(db))
    home, left = db, dict[str, str]()
    while True:
        store = RevisionStore(state_of(home))
        if _is_current(store, root, options, left):
            if left:
                tell(_as_of_the_last_build(left))
            return resolve_graph(home)
        if home == db and not ((there or store.current() is not None) and _may_write(store.state_dir)):  # a torn one was asked for here too
            home = _private(db, root)
        elif not store.wait():  # a build that ran may have been just the one that is needed
            last = store.input_dir()
            _update(home, root, options, last, apart=apart)
            made = store.input_dir()
            if left := _still_left(left, last, made) | _cannot_be_read(made, root, options):
                tell(_as_of_the_last_build(left))
            return resolve_graph(home)


def _origin(db: Path, repo: str | Path | None) -> tuple[Path | None, BuildOptions]:
    """The project on this machine that the graph is of, or would be of, and what it is built with. ``repo`` as above."""
    for graph in RevisionStore(state_of(db)).reuse_order() or [graph_dir(db)]:  # a kept one says it for one that is torn
        if BuildManifest.load(graph) is not None:
            return project_of(graph / DATABASE, repo), BuildOptions.of(graph)
    return project_of(db, repo), BuildOptions()


def _private(db: Path, root: Path) -> Path:
    """A file for the graph of ``root`` in the user's own cache, which starts from the one at ``db`` where there is one."""
    named = b"" if db.name == DATABASE else os.fsencode(state_of(db))  # one of several of a project, maybe with other options
    before = RevisionStore(state_of(db))

    def start(own: RevisionStore) -> None:
        published, database = before.input_dir(), before.database()
        if published is not None and database is not None and database.exists():
            staging = own.stage(seed_from=published)
            clone_or_copy(database, staging / DATABASE)
            own.publish(staging, current.sha if (current := before.current()) else "")

    return _kept(root, named, start)


def _in_this_version(database: Path) -> Path:
    """``database``, or where an earlier version of code-intel wrote it in a way of its own, the same graph as this one writes it:
    from the content that lies beside it, once, in the user's own cache. A published graph is never changed."""
    folder = database.parent
    content = folder / "graph.pickle"
    if not (database.is_file() and content.is_file()) or is_a_copy(database) or GraphStore(database).is_readable():
        return database
    ours = [path for name in _BESIDE if (folder / name).exists() for path in (folder / name, *sorted((folder / name).rglob("*")))]
    # Another graph can come to the same place, from an archive also with the same names and times.
    stamps = [(str(path.relative_to(folder)), stamp(path)) for path in (database, *ours)]
    state = hashlib.sha256(repr(stamps).encode()).hexdigest()

    def start(own: RevisionStore) -> None:
        with contextlib.suppress(UnreadableGraph):  # then who opens the database says so
            graph, _ = KnowledgeGraph.deserialize(content)
            staging = own.stage()
            for path in ours:
                if path.is_dir():
                    (staging / path.relative_to(folder)).mkdir()
                else:
                    clone_or_copy(path, staging / path.relative_to(folder))
            with GraphStore(staging / DATABASE) as store:
                store.init_db()
                store.bulk_load(graph)
            own.publish(staging, state)

    kept = RevisionStore(state_of(_kept(folder, database.name.encode(), start, state))).current()
    return kept.path / DATABASE if kept is not None and kept.sha == state else database


def _kept(of: Path, named: bytes, start: Callable[[RevisionStore], None], state: str = "") -> Path:
    """A graph in the user's own cache for ``of``, a project or a graph, and what else tells it from others (``named``). The first
    to need it calls ``start``, and so does who needs the one of another ``state``: then the last ones stay, as after a build. All
    of it goes when ``of`` is gone."""
    graphs = _cache() / "graphs"
    folder = graphs / f"{of.name}-{hashlib.sha256(os.fsencode(of.resolve()) + named).hexdigest()[:16]}"
    own = RevisionStore(folder)

    def is_there() -> bool:
        return (current := own.current()) is not None and state in ("", current.sha)

    if not is_there():
        _forget_projects_that_are_gone(graphs)
        with own.lock(wait=True):
            (folder / _PROJECT_FILE).write_text(str(of.resolve()))
            if not is_there():
                start(own)
                own.gc()
    return folder / DATABASE


def is_read_over(db: Path) -> bool:
    """Whether the graph is one that :func:`_in_this_version` made. It stays as it is; another one can come where it was read from."""
    note = state_dir_of(db) / _PROJECT_FILE
    return note.is_file() and (Path(note.read_text()) / "graph.pickle").is_file()


def _cache() -> Path:
    """The user's cache folder, or where that may not be written, as in many containers, one of the user's among the temporary
    files."""
    with contextlib.suppress(OSError, RuntimeError):  # RuntimeError: a user without a home
        cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "code-intel"
        (cache / "graphs").mkdir(parents=True, exist_ok=True)
        if os.access(cache / "graphs", os.W_OK | os.X_OK):
            return cache
    temporary = Path(tempfile.gettempdir()) / f"code-intel-{os.getuid() if hasattr(os, 'getuid') else 'cache'}"
    (temporary / "graphs").mkdir(mode=0o700, parents=True, exist_ok=True)
    if temporary.is_symlink() or not os.access(temporary / "graphs", os.W_OK | os.X_OK):
        raise UpdateFailed(f"{temporary} is not a folder that this user may write")
    return temporary


def _forget_projects_that_are_gone(graphs: Path) -> None:
    """Remove the private graphs of what is no longer on this machine, such as a worktree that was removed."""
    for note in graphs.glob(f"*/{_PROJECT_FILE}"):
        with contextlib.suppress(OSError):
            if not note.parent.is_symlink() and not Path(note.read_text()).exists():
                shutil.rmtree(note.parent)


def _may_write(state_dir: Path) -> bool:
    try:
        refuse_links(state_dir)
    except LinkedState:
        return False
    return os.access(state_dir if state_dir.exists() else state_dir.parent, os.W_OK | os.X_OK)


def _given(options: BuildOptions) -> tuple[str, tuple[str, ...], Path | None, Path | None, tuple[str, ...]]:
    exclude_file, config = (Path(path) if path else None for path in (options.exclude_file, options.config))
    return options.frontend, options.exclude, exclude_file, config, options.no_language


def _still_left(left: dict[str, str], last: Path | None, now: Path | None) -> dict[str, str]:
    """Those of these edits that the update left to the next build. One that had to build the whole graph has read them."""
    if last is None or now is None:
        return {}
    before, after = ((manifest.read_files or {}) if (manifest := BuildManifest.load(folder)) else {} for folder in (last, now))
    return {path: why for path, why in left.items() if not why and before.get(path) == after.get(path)}


def _cannot_be_read(graph: Path | None, root: Path, options: BuildOptions) -> dict[str, str]:
    """The files that the build of this graph could not read, with what the answer says of each."""
    manifest = BuildManifest.load(graph) if graph is not None else None
    return named(manifest, graph, repositories(root, *_given(options))) if graph is not None and manifest is not None else {}


def _as_of_the_last_build(left: dict[str, str]) -> str:
    """What the answer lacks: a Python file that cannot be read now, and the edits of a language whose update takes longer than a question
    should wait."""
    said = [why for _, why in sorted(left.items()) if why]
    said[_TOLD:] = [f"{len(said) - _TOLD} more files cannot be read."] if len(said) > _TOLD else []
    if others := [path for path, why in left.items() if not why]:
        more = f"{min(others)} and {len(others) - 1} more files changed"
        changed, it = (f"{others[0]} changed", "it") if len(others) == 1 else (more, "them")
        said.append(f"{changed} since the graph was built; the answer has {it} as before. `code-intel build --incremental` brings {it} in.")
    return " ".join(said)


def _is_current(store: RevisionStore, root: Path, options: BuildOptions, left: dict[str, str]) -> bool:
    current = store.input_dir()
    if current is None:
        return False
    return matching_revision(root, [current], *_given(options), worktree_status(root), left=left) is not None


def bring_in(db: Path, repo: Path, tell: Callable[[str], object]) -> None:
    """Bring the graph that is there up to date with all files, as ``code-intel build --incremental`` does: also with those that no
    question waits for, so that each answer would name them. ``tell`` hears of it before. :class:`UpdateFailed` says why it could not,
    also that another build runs: that is not waited for."""
    root, options = _origin(db, repo)
    store, left = RevisionStore(state_of(db)), dict[str, str]()
    if root is None or not _may_write(store.state_dir):
        return
    if _is_current(store, root, options, left) and not left:
        return
    tell("bringing the graph up to date with these files...")
    from code_intel.cli import build  # as below

    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            build.main(["--repo", str(root), "--db", str(db), "--incremental", *options.arguments()], standalone_mode=False)
    except (SystemExit, click.ClickException) as exc:
        if not isinstance(exc, SystemExit) or exc.code:
            raise UpdateFailed(said.getvalue().strip() or str(exc)) from exc


def _update(home: Path, root: Path, options: BuildOptions, last: Path | None, *, apart: bool) -> None:
    """``code-intel build --incremental``, as a user would run it, and why. What it prints is not the answer: a build of the
    whole graph shows its steps on stderr, an update after a change of the code only what went wrong. ``last``: the folder of
    the graph that is there."""
    whole = last is None or not has_same_inputs(last, root, *_given(options))
    if last is None:
        why = f"Building the graph of {root}, once..."
    elif whole:
        why = f"The graph of {root} is from another version of code-intel, or of other settings: building it again, once..."
    else:
        why = "The code changed since the graph was built: updating it..."
    click.echo(why, err=True)
    arguments = ["--repo", str(root), "--db", str(home), "--incremental", "--wait", "--for-a-question", *options.arguments()]
    if apart:
        command = [sys.executable, "-P", "-c", "from code_intel.cli import cli; cli()", "build", *arguments]
        done = subprocess.run(command, stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", check=False)
        if done.returncode:
            raise UpdateFailed(f"The graph could not be brought up to date:\n{(done.stderr or done.stdout).strip()}")
        return
    from code_intel.cli import build  # the build's libraries: a question that finds its graph up to date does without

    said = sys.stderr if whole else io.StringIO()
    try:
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            build.main([*arguments, "--verbose"] if whole else arguments, standalone_mode=False)
    except BaseException:
        if isinstance(said, io.StringIO):
            click.echo(said.getvalue(), err=True, nl=False)
        raise
