"""A question is answered from the code as it is now: before it, the graph is compared with the files, and updated where they
differ. The comparison reads no file whose stamp is still the one that the build saw, and there is none while nothing on the disk moved
(:mod:`code_intel.freshness.seen`). So its modules, which know every language, are imported where it begins and not here."""

from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator, Mapping
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import TYPE_CHECKING, ParamSpec, TypeVar

import click
from click.core import ParameterSource

from code_intel.db import GraphStore, UnreadableDatabase
from code_intel.freshness.made_here import MadeHere, hand_on_what_costs, keep_sums
from code_intel.freshness.revisions import (
    CURRENT_FILE,
    DATABASE,
    GRAPHS_DIR,
    LOCK_FILE,
    STATE_DIR,
    LinkedState,
    RevisionStore,
    UpdateWait,
    clone_or_copy,
    graph_dir,
    is_a_copy,
    refuse_links,
    resolve_graph,
    state_dir_of,
    state_of,
)
from code_intel.freshness.seen import NOTE, Look, Seen, as_noted, is_untouched, of_the_same
from code_intel.git_settings import NO_NET, with_variables
from code_intel.graph import KnowledgeGraph, UnreadableGraph
from code_intel.repo_top import CONFIG_FILENAME, as_outside_a_hook
from pipeline.cargo_home import checking_crates
from pipeline.file_state import FOLDER, MISSING, UNREAD, FileState, as_read, is_unparsed, stamp

if TYPE_CHECKING:
    from code_intel.freshness.options import BuildOptions
    from pipeline.scan import Scanner

P = ParamSpec("P")
R = TypeVar("R")
#: Gets a line for who asks.
Tell = Callable[[str], None]
#: Gets what a look at the disk found, where nothing moved.
Saw = Callable[[Seen], None]

#: Marks a command that answers from a graph (:func:`from_the_code_as_it_is`).
ASKS = "asks_the_code_as_it_is"
#: What a build writes beside the database, by name: the graph's content, its search indexes (a folder each for their parts) and
#: what it was built from. Not its sums, which are of that very database.
_BESIDE = (
    "graph.pickle", "manifest.json", "build_options.json", "symbols.json", "names.json", "neighbours.npz",
    "text_representations.json", "search_manifest.json", "bm25_index.json", "bm25_index.parts", "bm25_body.json", "bm25_body.parts",
    "embedding_index.npy", "embedding_index_doc_ids.json", "embedding_local.npy", "embedding_local_doc_ids.json", "embedding_manifest.json",
    "sources.sha256", "texts",
)  # fmt: skip
#: So many of the files that cannot be read are told with their line.
_TOLD = 3
#: In the folder of a private graph: the path of its project, or of the graph that it was read from.
_PROJECT_FILE = "PROJECT"
#: How a build for a question ends that found another graph than the question had looked at: maybe one with other options.
OVERTAKEN = 75


class UpdateFailed(click.ClickException, RuntimeError):
    """The graph that a question needs cannot be built, for the reason that this holds."""


def is_gone(graph: Path) -> UpdateFailed:
    return UpdateFailed(f"the graph {graph} is not there any more, or says nothing of how it was built. Build it again as it was built.")


def from_the_code_as_it_is(command: Callable[P, R]) -> Callable[P, R]:
    """Decorator for the function of a click command with ``--db``: it gets the database file of a graph that is up to date,
    in the folder of one revision, so all that it reads there is of the same moment."""

    @wraps(command)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        db = kwargs.get("db") or Path(str(kwargs["repo"]), STATE_DIR, DATABASE)
        given = click.get_current_context().get_parameter_source("repo") not in (None, ParameterSource.DEFAULT)
        repo, began = str(kwargs["repo"]) if given else None, datetime.now(UTC)
        found = up_to_date(str(db), repo)
        kwargs["db"] = str(found if found.exists() else db)  # of a graph that is not there the command speaks as it was typed
        try:
            return command(*args, **kwargs)
        except Exception as error:
            if not can_be_mended(error, str(db), repo, found, began):
                raise
            kwargs["db"] = str(up_to_date(str(db), repo))
            return command(*args, **kwargs)

    setattr(wrapper, ASKS, True)
    return wrapper


def _is_meant(error: Exception) -> bool:
    """Whether a command ended on purpose, such as for a symbol that is not there: with an error of click's own, and not because a file of the
    graph cannot be read."""
    unread = any(isinstance(each, UnreadableDatabase | json.JSONDecodeError) for each in (error, error.__cause__))
    return isinstance(error, click.ClickException | click.exceptions.Exit | click.Abort) and not unread


def can_be_mended(error: Exception, db: str | Path, repo: str | Path | None, found: Path, began: datetime) -> bool:
    """After an answer from the graph ``found`` failed: whether that graph is damaged, and another look can build it again. The note that it
    was up to date goes then, for the disk itself can spoil a file and leave its time. Not a revision that ``db`` names by its own path, which
    nobody builds again, nor one that was published since the question ``began``: the next would be no better."""
    if _is_meant(error):
        return False
    db = Path(db).absolute()
    current = RevisionStore(state_dir_of(found)).current()
    if state_dir_of(db) != state_of(db) or (current is not None and current.published_at > began.isoformat()):
        return False
    root, _ = _origin(db, repo)
    if root is None or not MadeHere(root).is_damaged(found.parent):
        return False
    with contextlib.suppress(OSError):
        (found.parent / NOTE).unlink(missing_ok=True)
    return True


def _on_stderr(text: str) -> None:
    click.echo(text, err=True)


@checking_crates()
def up_to_date(
    db: str | Path,
    repo: str | Path | None = None,
    *,
    apart: bool = False,
    tell: Tell = _on_stderr,
    saw: Saw = lambda seen: None,
    first: bool = True,
    _wait: UpdateWait | None = None,
) -> Path:
    """The database file to read for a question on ``db``, once the graph is that of the files as they are now. ``repo`` is where
    the user says that the project is, for a graph whose own project is not found.

    Read as it is, for there is nothing to compare it with: a graph whose project is not on this machine, or one where git gives
    no answer. So is a revision that is named by its own path. Nothing builds these again, so of one that an earlier version wrote
    the content is read (:func:`_in_this_version`). A project without a graph gets its first one here, in a folder of
    the user's own, as nobody asked for one in the project. So does a graph that nothing may be written beside.
    ``apart``: an update runs in a process of its own, for a server, which holds the graph open and lives on. ``tell`` gets a line
    for who asks when a changed file is not in the graph (:func:`~code_intel.freshness.current.waited_for`). ``saw`` gets what the look at
    the disk found where nothing moved, so that the question need not look again. ``first``: whether a project may get its first graph.
    That one knows of no option of a graph that was there, so it would have what this left out.
    """
    db = Path(db).absolute()
    if not first and not resolve_graph(db).is_file():
        raise is_gone(db)
    if state_dir_of(db) != state_of(db):
        return _in_this_version(db)
    if _nothing_moved(db, repo, tell, saw):
        return resolve_graph(db)
    for cache in _caches() if db.parent.name == STATE_DIR else ():
        own = _folder_of(cache, db.parent.parent, _name_of(db))
        if _is_the_users(own) and _nothing_moved(own / DATABASE, repo, tell, saw):
            return resolve_graph(own / DATABASE)
    from code_intel.freshness.current import git_answers, matching_revision
    from pipeline.git_head import worktree_status
    from pipeline.scan import Scanner

    before = RevisionStore(state_of(db)).input_dir()  # looked at before its options are: these are of no later one
    root, options = _origin(db, repo, first)
    there = resolve_graph(db).exists()
    status = worktree_status(root) if root is not None else None
    if root is None or (there and not git_answers(status, root, *_given(options))):
        return _in_this_version(resolve_graph(db))
    home = db
    while True:
        store, names, left = RevisionStore(state_of(home)), list[str](), dict[str, str]()
        if home != db and _nothing_moved(home, repo, tell, saw):
            return resolve_graph(home)
        current, look, files = store.input_dir(), _look(store, db, root, options), Scanner()
        if current is not None and matching_revision(root, [current], *_given(options), status, left=left, names=names, scanner=files):
            _tell_what_is_left(left, tell)
            _note(look, store, current, root, options, repo, left, *names)
            return resolve_graph(home)
        if home == db and not ((there or store.current() is not None) and _may_write(store.state_dir)):  # a torn one was asked for here too
            home = _private(db, root)
            continue
        last = before if home == db else current  # the revision whose options we read, even if another was published since
        # Let waiting servers use the freshness note too. Never wait for our own lock when comparing again.
        _wait = _wait or UpdateWait()
        with store.starting_update(_wait) if apart else contextlib.nullcontext(()) as held:
            if held is None or store.wait() or (apart and store.input_dir() != last):
                break
            if not _update(home, root, options, last, files, apart=apart, pass_fds=held):
                break
            made = store.input_dir()
            if made is not None and current is not None and MadeHere(root).newest_of([current]) is None:
                # it was made from another graph than the one that this list is of, which may have had an edit that this one lacks
                of_made = dict[str, str]()
                matching_revision(root, [made], *_given(options), worktree_status(root), left=of_made)
                left = {path: why for path, why in of_made.items() if not why}
            else:
                left = _still_left(left, current, made)
            left |= _cannot_be_read(made, root, options)
            _tell_what_is_left(left, tell)
            if made is not None:
                _note(look, store, made, root, options, repo, left)
            return resolve_graph(home)
    # Another build may have used different options, or another edit may have arrived while we waited.
    return up_to_date(db, repo, apart=apart, tell=tell, saw=saw, first=first, _wait=_wait)


def _nothing_moved(db: Path, repo: str | Path | None, tell: Tell, saw: Saw) -> bool:
    """Whether the last answer from the graph fits the code still. Who asks hears again what it lacks."""
    current = RevisionStore(state_of(db)).current()
    seen = as_noted(current.path, repo) if current is not None else None
    if seen is None:
        return False
    _tell_what_is_left(seen.left, tell)
    saw(seen)
    return True


def _look(store: RevisionStore, db: Path, root: Path, options: BuildOptions) -> Look | None:
    """At all that decides which files the graph of ``store`` is made of, and at the graph ``db`` that somebody asks for: once a build
    makes one there, it is not answered from another any more."""
    from code_intel.freshness.current import repositories
    from pipeline.scan import leads_out

    roots, config = repositories(root, *_given(options)).values(), root / CONFIG_FILENAME
    beside = [config, *(Path(path) for path in (options.config, options.exclude_file) if path)]
    asked = RevisionStore(state_of(db))
    beside += [asked.state_dir / CURRENT_FILE] if asked.state_dir != store.state_dir else []
    shut = {config.absolute()} if config.is_symlink() and leads_out(root, [CONFIG_FILENAME]) else set()
    return Look.at(roots, beside, store.own_folder, store.input_dir(), shut)


def _note(
    look: Look | None,
    store: RevisionStore,
    graph: Path,
    root: Path,
    options: BuildOptions,
    repo: str | Path | None,
    left: Mapping[str, str],
    names: str | None = None,
) -> None:
    """Keep what makes the ``graph`` up to date, so that the next question need not compare it. ``names``: what git listed for the
    comparison; without one the graph was just made, and its manifest says it. No answer waits for a note that cannot be made."""
    from code_intel.freshness.current import goes_by, has_same_inputs, not_read, read_of, repositories
    from code_intel.freshness.options import project_of
    from code_intel.freshness.unreadable import place
    from code_intel.repo_config import ConfigError
    from code_intel.skills.sites import Mounts
    from code_intel.skills.words import differences
    from pipeline.fingerprint import BuildManifest
    from pipeline.languages.of_file import is_program
    from pipeline.scan import Scanner

    manifest = BuildManifest.load(graph)
    if look is None or manifest is None or graph.parent != store.graphs or not has_same_inputs(graph, root, *_given(options)):
        return
    given = repo if project_of(graph / DATABASE) is None else None
    scanner = Scanner()  # one list of git's for all that the note asks; the look says at its end that it still holds

    def went_by(certain: bool) -> bool:
        changed = {folder for _language, folder in manifest.looked_for.changed_folders(root)}
        if changed == left.keys() & {folder for _language, folder in manifest.looked_for.folders}:
            return certain or goes_by(manifest, names or manifest.listed, root, *_given(options), scanner)
        return False

    def directory() -> dict[str, tuple[list[str], list[str]]]:
        with contextlib.suppress(UnreadableDatabase), contextlib.closing(GraphStore(graph / DATABASE)) as adapter:
            adapter.init_db(read_only=True)
            return differences(adapter, Mounts.by_root(mounted))
        return {}  # a damaged one: who opens it for the answer says so

    with contextlib.suppress(ConfigError, RuntimeError, subprocess.SubprocessError):  # settings or a branch that broke just now
        mounted = repositories(root, *_given(options))
        opened = {path for path, state in (manifest.read_files or {}).items() if as_read(state) not in (MISSING, FOLDER, UNREAD)}
        if (read := read_of(manifest, mounted)) is not None and not _is_behind_a_link(opened.union(left), mounted, scanner):
            # as they were when they were compared: an edit since then is one that nobody has looked at
            same = {place(path, mounted): FileState(0, 0, 0, 0, digest) for path, why in left.items() if (digest := of_the_same(why))}
            # nobody can read these, and the graph lacks no edit of them; one that is left to the next build has no word of its own
            as_it_is = {file for path, why in left.items() if why and (file := place(path, mounted)) in read and is_unparsed(read[file])}
            read, edited = {**read, **same}, {place(path, mounted) for path in left} - same.keys() - as_it_is
            others = not_read(manifest, mounted, scanner)
            notes = manifest.looked_for
            look.note(
                graph,
                read,
                notes.folders_on_disk(root, others),
                given,
                went_by,
                left,
                edited,
                others,
                is_program,
                directory,
                cargo=notes.uses_cargo(),
            )


def _is_behind_a_link(files: Iterable[str], mounted: Mapping[str, Path], scanner: Scanner) -> bool:
    """Whether one of these files, by their paths in the graph, stands now behind a link that no build follows. Then it is not opened for a
    note either. The ``scanner`` knows it of all that git lists."""
    listed = {mount: set(scanner.files(root)) for mount, root in mounted.items()}
    for path in files:
        if not os.path.isabs(path):
            mount = max((mount for mount in mounted if path.startswith(mount)), key=len)
            if (name := path.removeprefix(mount)) not in listed[mount] and scanner.leads_out(mounted[mount], name):
                return True
    return False


@contextlib.contextmanager
def leaving_a_note(db: Path, root: Path, options: BuildOptions) -> Iterator[None]:
    """For a build that somebody runs, by hand or from a hook of git: the first question after it finds noted what each later one does
    (:func:`_note`). By the same rule: the look is taken before the build reads its first file, and has to hold at its end. Where it cannot
    be taken or written there is none: no build fails for it."""
    gone = OSError, ValueError, RuntimeError, subprocess.SubprocessError  # a file, a setting, a branch or a repository, as with a question
    db, look = db.absolute(), None  # a hook gives it from where it stands, and who asks later stands elsewhere
    store = RevisionStore(state_of(db), ours=db.name != DATABASE)
    with contextlib.suppress(*gone), as_outside_a_hook():  # the build itself says what is wrong
        store.make()  # a folder that comes later is a change of the project
        look = _look(store, db, root, options)
    yield
    with contextlib.suppress(*gone), as_outside_a_hook():
        if (made := store.input_dir()) is not None and as_noted(made, root) is None:
            _note(look, store, made, root, options, root, _cannot_be_read(made, root, options))


def _origin(db: Path, repo: str | Path | None, first: bool = True) -> tuple[Path | None, BuildOptions]:
    """The project on this machine that the graph is of, or would be of, and what it is built with. ``repo`` and ``first`` as above."""
    from code_intel.freshness.options import BuildOptions, project_of

    for graph in RevisionStore(state_of(db)).reuse_order() or [graph_dir(db)]:  # a kept one says it for one that is torn
        if (options := BuildOptions.said_of(graph)) is not None:
            return project_of(graph / DATABASE, repo), options
    if not first:
        raise is_gone(db)
    return project_of(db, repo), BuildOptions()


def _private(db: Path, root: Path) -> Path:
    """A file for the graph of ``root`` in the user's own cache, which starts from the one at ``db`` where there is one."""
    before = RevisionStore(state_of(db))

    def start(own: RevisionStore) -> None:
        published, database, made_here = before.input_dir(), before.database(), MadeHere(root)
        if published is not None and made_here.is_damaged(published):  # a graph is built then, and nothing else of this one goes into it
            staging = own.stage()
            hand_on_what_costs(published, staging)
            own.publish(staging)
        elif published is not None and database is not None and database.exists():
            of_our_own = made_here.files_of(published)
            staging = own.stage(seed_from=published, only=of_our_own)
            clone_or_copy(database, staging / DATABASE)
            sums = keep_sums(staging) if made_here.sums_of(published) else {}  # nothing says of one without any that it is whole
            made = own.publish(staging, current.sha if (current := before.current()) else "")
            made_here.note_build(made.rev, sums if of_our_own is not None else {})

    return _kept(root, _name_of(db), start)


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
            graph = KnowledgeGraph.of_an_older_version(content)
            staging = own.stage()
            for path in ours:
                if path.is_dir():
                    (staging / path.relative_to(folder)).mkdir()
                else:
                    clone_or_copy(path, staging / path.relative_to(folder))
            with GraphStore(staging / DATABASE) as store:
                store.init_db()
                store.bulk_load(graph)
            keep_sums(staging)
            own.publish(staging, state)

    kept = RevisionStore(state_of(_kept(folder, database.name.encode(), start, state))).current()
    return kept.path / DATABASE if kept is not None and kept.sha == state else database


def _kept(of: Path, named: bytes, start: Callable[[RevisionStore], None], state: str = "") -> Path:
    """A graph in the user's own cache for ``of``, a project or a graph, and what else tells it from others (``named``). The first
    to need it calls ``start``, and so does who needs the one of another ``state``: then the last ones stay, as after a build. All
    of it goes when ``of`` is gone."""
    folder = _folder_of(_cache(), of, named)
    own = RevisionStore(folder)

    def is_there() -> bool:
        return (current := own.current()) is not None and state in ("", current.sha)

    if not is_there():
        _forget_projects_that_are_gone(folder.parent)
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


def _name_of(db: Path) -> bytes:
    """What tells the graph from others of its project, which may have other options."""
    return b"" if db.name == DATABASE else os.fsencode(state_of(db))


def _folder_of(cache: Path, of: Path, named: bytes) -> Path:
    return cache / "graphs" / f"{of.name}-{hashlib.sha256(os.fsencode(of.resolve()) + named).hexdigest()[:16]}"


def _is_the_users(folder: Path) -> bool:
    """Whether the folder is there, and nobody else made it: anyone can among the temporary files."""
    try:
        there = os.lstat(folder)
    except OSError:
        return False
    return stat.S_ISDIR(there.st_mode) and there.st_uid == os.getuid()


def _caches() -> list[Path]:
    """The user's cache folder, and one of the user's among the temporary files, as far as there are any."""
    return [folder for folder in (_user_cache(), _temporary()) if folder is not None]


def _user_cache() -> Path | None:
    """The persistent cache only. Standard declarations never go into the temporary folder."""
    try:
        return Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "code-intel"
    except RuntimeError:  # a user without a home
        return None


def _temporary() -> Path | None:
    """None where nothing may be written anywhere, as in the sandbox of an agent: Python looks for a folder by writing in it."""
    try:
        return Path(tempfile.gettempdir()) / f"code-intel-{os.getuid()}"
    except FileNotFoundError:
        return None


def private_cache(cache: Path | None, name: str, roots: Iterable[Path]) -> Path | None:
    """Private records outside every input checkout. The checkout itself can be a child of the cache."""
    if cache is None or not cache.is_absolute():
        return None
    folder = cache / name
    final = folder.resolve()
    if any(final.is_relative_to(root.resolve()) for root in roots):
        return None
    for directory in (cache.parent, cache, folder):
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not _is_the_users(directory) or directory.stat().st_mode & 0o022:
            return None
    return folder if not folder.stat().st_mode & 0o077 else None


def _cache() -> Path:
    """The first of them that may be written, made where it is not there. The user's own may not in many containers."""
    caches, temporary = _caches(), _temporary()
    for cache in caches:
        with contextlib.suppress(OSError):
            (cache / "graphs").mkdir(mode=0o700 if cache == temporary else 0o777, parents=True, exist_ok=True)
            if os.access(cache / "graphs", os.W_OK | os.X_OK) and not (cache == temporary and cache.is_symlink()):
                return cache
    raise UpdateFailed(
        f"The graph has to be built, and this user may write neither beside it nor in {' or '.join(map(str, caches)) or 'any other folder'}. "
        "Run `code-intel build` as one who may, or allow one of these folders."
    )


def _forget_projects_that_are_gone(graphs: Path) -> None:
    """Remove the private graphs of what is no longer on this machine, such as a worktree that was removed."""
    for note in graphs.glob(f"*/{_PROJECT_FILE}"):
        with contextlib.suppress(OSError):
            if not note.parent.is_symlink() and not Path(note.read_text()).exists():
                shutil.rmtree(note.parent)


def _may_write(state_dir: Path) -> bool:
    try:
        refuse_links(state_dir)
    except (LinkedState, PermissionError):  # there is a link, or a folder that may not be looked into
        return False
    lock, graphs = state_dir / LOCK_FILE, state_dir / GRAPHS_DIR
    folders = [state_dir if state_dir.exists() else state_dir.parent, *([graphs] if graphs.exists() else [])]
    return all(os.access(folder, os.W_OK | os.X_OK) for folder in folders) and (not lock.exists() or os.access(lock, os.W_OK))


def _given(options: BuildOptions) -> tuple[str, tuple[str, ...], Path | None, Path | None, tuple[str, ...]]:
    exclude_file, config = (Path(path) if path else None for path in (options.exclude_file, options.config))
    return options.frontend, options.exclude, exclude_file, config, options.no_language


def _still_left(left: dict[str, str], last: Path | None, now: Path | None) -> dict[str, str]:
    """Those of these edits that the update left to the next build. One that had to build the whole graph has read them."""
    from pipeline.fingerprint import BuildManifest

    if last is None or now is None:
        return {}
    before, after = ((manifest.read_files or {}) if (manifest := BuildManifest.load(folder)) else {} for folder in (last, now))
    return {path: why for path, why in left.items() if not why and before.get(path) == after.get(path)}


def _cannot_be_read(graph: Path | None, root: Path, options: BuildOptions) -> dict[str, str]:
    """The files that the build of this graph could not read, with what the answer says of each."""
    from code_intel.freshness.current import repositories
    from code_intel.freshness.unreadable import named
    from pipeline.fingerprint import BuildManifest

    manifest = BuildManifest.load(graph) if graph is not None else None
    return named(manifest, graph, repositories(root, *_given(options))) if graph is not None and manifest is not None else {}


def _tell_what_is_left(left: Mapping[str, str], tell: Tell) -> None:
    if missing := {path: why for path, why in left.items() if not of_the_same(why)}:
        tell(_as_of_the_last_build(missing))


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


def bring_in(db: Path, repo: Path, tell: Callable[[str], object]) -> None:
    """Bring the graph that is there up to date with all files, as ``code-intel build --incremental`` does: also with those that no
    question waits for, so that each answer would name them. ``tell`` hears of it before. :class:`UpdateFailed` says why it could not,
    also that another build runs: that is not waited for."""
    from code_intel.freshness.current import matching_revision
    from pipeline.git_head import worktree_status

    root, options = _origin(db, repo)
    store, left = RevisionStore(state_of(db)), dict[str, str]()
    if root is None or not _may_write(store.state_dir):
        return
    current = store.input_dir()
    if current is not None and matching_revision(root, [current], *_given(options), worktree_status(root), left=left) and not left:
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


def _update(
    home: Path, root: Path, options: BuildOptions, last: Path | None, files: Scanner, *, apart: bool, pass_fds: tuple[int, ...] = ()
) -> bool:
    """``code-intel build --incremental``, as a user would run it, and why. What it prints is not the answer: a build of the
    whole graph shows its steps on stderr, an update after a change of the code only what went wrong. ``last``: the folder of
    the graph that is there. ``files``: as the question has just seen them, so that the build need not look again. False, and nothing is
    built, where another build has published one since."""
    from code_intel.freshness.current import has_same_inputs
    from pipeline.fingerprint import BuildManifest

    whole = last is None or not has_same_inputs(last, root, *_given(options))
    of_other_inputs = whole and last is not None and BuildManifest.load(last) is not None
    damaged = last is not None and not of_other_inputs and not is_untouched(last) and MadeHere(root).is_damaged(last)
    if last is None:
        why = f"Building the graph of {root}, once..."
    elif damaged:
        why, whole = f"The graph of {root} is damaged: mending it, once...", True
    elif whole:
        why = f"The graph of {root} is from another version of code-intel, or of other settings: building it again, once..."
    else:
        why = "The code changed since the graph was built: updating it..."
    click.echo(why, err=True)
    arguments = ["--repo", str(root), "--db", str(home), "--incremental", "--wait", "--for-a-question", *options.arguments()]
    arguments += ["--in-place-of", last.name if last is not None else ""]
    if apart:
        command = [sys.executable, "-P", "-c", "from code_intel.cli import cli; cli()", "build", *arguments]
        there = {**os.environ, **NO_NET}
        done = subprocess.run(
            command, stdin=subprocess.DEVNULL, env=there, capture_output=True, text=True, errors="replace", check=False, pass_fds=pass_fds
        )
        if done.returncode == OVERTAKEN:
            return False
        if done.returncode:
            raise UpdateFailed(f"The graph could not be brought up to date:\n{(done.stderr or done.stdout).strip()}")
        return True
    from code_intel.cli import build  # the build's libraries: a question that finds its graph up to date does without
    from code_intel.commands import ends_with
    from pipeline.build_memory import set_aside_to_the_end

    said = sys.stderr if whole else io.StringIO()
    # build.main starts a new Click context. Only the outer question knows whether this process ends with it.
    ctx = click.get_current_context(silent=True)
    first = last is None or ((previous := BuildManifest.load(last)) is not None and previous.repo_root != str(root))
    once = first and ctx is not None and ends_with(ctx) and getattr(ctx.command.callback, ASKS, False)
    held = set_aside_to_the_end() if once else contextlib.nullcontext()
    try:
        with held, contextlib.redirect_stdout(said), contextlib.redirect_stderr(said), with_variables(NO_NET):
            build.main([*arguments, "--verbose"] if whole else arguments, standalone_mode=False, obj=files)
    except BaseException as ended:
        if isinstance(ended, SystemExit) and ended.code == OVERTAKEN:
            return False
        if isinstance(said, io.StringIO):
            click.echo(said.getvalue(), err=True, nl=False)
        raise
    return True
