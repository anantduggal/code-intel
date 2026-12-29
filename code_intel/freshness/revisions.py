"""Graph revisions: every build writes a new directory and publishes it atomically.

Layout of a state directory (default ``.code-intel/``)::

    CURRENT              {"rev", "sha", "published_at"}: the revision readers use; replaced atomically
    build.lock           held by the one build that may run at a time
    .gitignore           "*": the repository's git leaves the folder out (:func:`make_state_dir`)
    graphs/<rev>/        graph.db, manifest.json, search sidecars, caches
    graphs/.staging-*/   a build in progress, never read

A build never writes into a directory a reader has open: servers keep serving
the old revision until they reopen, and need no lock to read it. A crash
before publish leaves CURRENT unchanged. Readers resolve CURRENT whenever they
open the graph.

``--db X/graph.db`` has its state in the folder ``X``. Any other name has a state
directory of its own beside it, ``X/one.db.code-intel/`` (:func:`state_of`), so
one folder can hold the graphs of several projects. All names in a folder shared
one state before: such a revision is of the database that its build wrote, and
the first build of that name starts from it.

A legacy state directory (graph files directly in it, no CURRENT) is still
read as-is. The first build publishes a revision; the legacy files are left in
place, unused.

What lies in ``graphs/`` need not be ours: ``--db`` may name any folder, and a
repository may bring a ``.code-intel`` of its own. A folder there is a revision,
or a build in progress, only with a name that a build gives. No other folder is
read, copied or deleted. A graph is read through a link (worktrees can share
one), but nothing is written where a link leads: :func:`refuse_links`.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import shutil
import stat
import sys
import time
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from code_intel.freshness.seen import NOTE

CURRENT_FILE = "CURRENT"
GRAPHS_DIR = "graphs"
LOCK_FILE = "build.lock"
UPDATES_FILE = "freshness.jsonl"
STAGING_PREFIX = ".staging-"
STATE_DIR = ".code-intel"
DATABASE = "graph.db"  # in every revision, whatever name ``--db`` gives
OLD_HUBS = "hot_graph.json"
SUMS = "sums.json"  # in every revision, of its other files (:func:`code_intel.freshness.made_here.keep_sums`)
DEFAULT_KEEP = 3

_REVISION_NAME = re.compile(r"[0-9]{8}T[0-9]{12}Z-[^/\\]{1,12}")  # as ``publish`` gives it
_STAGING_NAME = re.compile(re.escape(STAGING_PREFIX) + r"[0-9]+-[0-9a-f]{8}")  # as ``stage`` gives it

# The database itself is rebuilt by every build; everything else (manifest,
# search sidecars, embedding and enrichment caches) seeds the next build. The entries
# of a state directory are never seeded: ``--db`` can name a folder that is both.
# graph.db.wal and graph.db.lock: beside a graph from before December 2026.
# Of older versions: ``graph.pickle`` held the graph a second time, before the store in SQLite; ``hot_graph.json`` held the answers of
# impact for a few symbols, which the server works out itself.
_NOT_SEEDED = (
    DATABASE,
    f"{DATABASE}.wal",
    f"{DATABASE}.lock",
    "graph.pickle",
    OLD_HUBS,
    ".lock",
    CURRENT_FILE,
    LOCK_FILE,
    GRAPHS_DIR,
    NOTE,
)


def clone_or_copy(src: Path, dst: Path) -> str:
    """Copy ``src`` to the new path ``dst``; a copy-on-write clone where the file system has one.

    Every build starts by copying the published revision into staging: the database for an incremental build (which
    patches it, GraphStore.update; 83 MB on Django) and the sidecars it reads or extends (search indexes,
    embedding arrays and caches). APFS ``clonefile`` and Linux ``FICLONE`` (btrfs, XFS, bcachefs) share the blocks
    until they change: on APFS a clone took 0.1-0.3 ms for 1-80 MB, where ``shutil.copy2`` took 150 ms for 80 MB.
    Elsewhere it is a plain copy. A symlink is followed, as by ``shutil.copy2``. Returns "clone" or "copy".

    The owner may write to the copy, also where nobody may write to ``src``: the build goes on in it.
    """
    how = _clone_or_copy(src, dst)
    dst.chmod(dst.stat().st_mode | stat.S_IWUSR)
    return how


def _clone_or_copy(src: Path, dst: Path) -> str:
    if sys.platform == "darwin":
        try:
            import ctypes
            import ctypes.util

            libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
            if libc.clonefile(os.fsencode(src), os.fsencode(dst), 0) == 0:
                return "clone"
        except (OSError, AttributeError):
            pass
    elif sys.platform.startswith("linux"):
        try:
            with open(src, "rb") as s, open(dst, "xb") as d:
                fcntl.ioctl(d.fileno(), 0x40049409, s.fileno())  # FICLONE
            return "clone"
        except OSError:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(dst)
    shutil.copy2(src, dst)
    return "copy"


def _seed(source: Path, staging: Path, with_database: bool = False) -> None:
    """Copy the previous state's files into staging, as clones where the file system has them. The database only
    ``with_database``, and never one of another name (:func:`_is_named`)."""
    for item in source.iterdir():
        # A question writes its note through a file and a folder beside it whose names begin like the note's: gone a moment later.
        if item.name in _NOT_SEEDED or item.name.startswith((STAGING_PREFIX, NOTE)) or _is_named(item):
            continue
        if item.is_dir():  # search segments (*.parts)
            (staging / item.name).mkdir()
            _seed(item, staging / item.name)
        else:
            clone_or_copy(item, staging / item.name)
    if with_database and (source / DATABASE).is_file():
        clone_or_copy(source / DATABASE, staging / DATABASE)


def _is_named(file: Path) -> bool:
    """Whether the file is a database under a name that ``--db`` gave, from when all names in a folder shared one state."""
    try:
        with open(file, "rb") as f:
            return file.name != DATABASE and f.read(4) == b"KUZU"
    except OSError:  # a folder, or gone
        return False


def _database_in(revision: Path) -> str | None:
    """What the database that the build of this revision wrote is called; None when it holds none, or when another build has
    just cleared it. A build carried those of other names along, which are older."""
    if (revision / DATABASE).exists():
        return DATABASE
    with contextlib.suppress(FileNotFoundError):
        found = [file for file in revision.iterdir() if _is_named(file)]
        return max(found, key=lambda file: file.stat().st_mtime_ns).name if found else None
    return None


def _waits_for_its_own(revision: Path) -> bool:
    """Whether a revision from when all names shared one state holds a database whose name has no state of its own yet."""
    folder = revision.parent.parent
    with contextlib.suppress(FileNotFoundError):  # another build has just cleared it: nothing waits there
        return any(RevisionStore(state_of(folder / file.name)).current() is None for file in revision.iterdir() if _is_named(file))
    return False


class BuildLocked(RuntimeError):
    """Another build holds the state directory's build lock."""


class LinkedState(OSError):
    """A link lies in the state directory, or is the state directory: nothing may be written there."""


def _link_in(place: Path) -> Path | None:
    """The first link in ``place``, itself included."""
    if place.is_symlink():
        return place
    folders = [place] if place.is_dir() else []
    while folders:
        # another build may move its folder into place, or take it away, while this one looks: what is gone leads nowhere
        with contextlib.suppress(FileNotFoundError), os.scandir(folders.pop()) as entries:
            for entry in entries:
                if entry.is_symlink():
                    return Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    folders.append(Path(entry.path))
    return None


def refuse_links(state_dir: Path) -> None:
    """LinkedState when a link could lead a write out of ``state_dir``. Ask before anything is written there.

    We never make a link in it, but git keeps links, so a repository can bring a ``.code-intel`` that has some. In a
    folder that is not ours, which the user gave with ``--db``, only what bears our names is asked: the rest is the
    user's own, and so is the folder, which may itself be a link (``/tmp`` is one on macOS).
    """
    places = [state_dir]
    if not state_dir.name.endswith(STATE_DIR):
        graphs = state_dir / GRAPHS_DIR
        places = [state_dir / name for name in (CURRENT_FILE, LOCK_FILE, UPDATES_FILE)]
        if graphs.is_symlink():
            places = [graphs]
        elif graphs.is_dir():
            places += [p for p in graphs.iterdir() if _REVISION_NAME.fullmatch(p.name) or _STAGING_NAME.fullmatch(p.name)]
    for place in places:
        if link := _link_in(place):
            raise LinkedState(f"{link} is a link, and code-intel writes nothing where a link leads")


def _keeps_itself_out(state_dir: Path, ours: bool) -> bool:
    return ours or state_dir.name == STATE_DIR


def make_state_dir(state_dir: Path, ours: bool = False) -> None:
    """Make ``state_dir``, or LinkedState (:func:`refuse_links`).

    ``.code-intel`` keeps itself out of the repository's git, as ``.venv`` and ``.mypy_cache`` do, and so does a folder that is
    ``ours``. A ``.gitignore`` that is there stays as it is. A folder that the user named with ``--db`` gets none, even
    if its name ends like ours: it would hide the user's own files, from git and from a build. There only ``graphs/`` stays out
    (:meth:`RevisionStore.stage`).
    """
    refuse_links(state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)
    if _keeps_itself_out(state_dir, ours):
        with contextlib.suppress(FileExistsError), open(state_dir / ".gitignore", "x") as f:
            f.write("*\n")


@dataclass(frozen=True)
class Revision:
    rev: str
    path: Path
    sha: str
    published_at: str


@dataclass
class UpdateWait:
    """One allowance across all comparisons for a question. Waiting for build.lock already happens without sharing."""

    # About three times the longest launch plus publication tail measured under load (1.70 s).
    remaining: float = 5.0


class RevisionStore:
    """Revisions of one state directory (:func:`state_of`)."""

    def __init__(self, state_dir: str | Path, ours: bool = False) -> None:
        """``ours``: :func:`state_of` made its name, so the folder is not one that the user named."""
        self.state_dir = Path(state_dir)
        self._ours = ours
        self.graphs = self.state_dir / GRAPHS_DIR
        self._name = self.state_dir.name.removesuffix(STATE_DIR) if self.state_dir.name.endswith(STATE_DIR) else ""

    def make(self) -> None:
        """The folder, for who writes the first thing in it."""
        make_state_dir(self.state_dir, self._ours)

    # -- reading ------------------------------------------------------------

    def current(self) -> Revision | None:
        """The published revision, or None (no CURRENT, or unreadable). When it names one that is gone, or one of another name
        from when they shared this state, the newest that is ours."""
        try:
            data = json.loads((self.state_dir / CURRENT_FILE).read_text())
            rev = str(data["rev"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        path = self.graphs / rev
        if not _REVISION_NAME.fullmatch(rev):
            return None
        if _database_in(path) in (DATABASE, None) and path.is_dir():
            return Revision(rev=rev, path=path, sha=str(data.get("sha", "")), published_at=str(data.get("published_at", "")))
        kept = self.revisions()
        return Revision(rev=kept[-1], path=self.graphs / kept[-1], sha="", published_at="") if kept else None

    @property
    def own_folder(self) -> Path:
        """The folder in which nothing is the user's: ``--db`` can name one of theirs."""
        return self.state_dir if _keeps_itself_out(self.state_dir, self._ours) else self.graphs

    def input_dir(self) -> Path | None:
        """Where the next build reads its previous state from."""
        cur = self.current()
        return cur.path if cur else next((path for path in self._shared() if _database_in(path) == self._name), None)

    def database(self) -> Path | None:
        """The database of the published revision. For a name that has no state of its own yet, that of its last build, or the
        copy that a build of another name carried along, beside which nothing else is of this graph."""
        if cur := self.current():
            return cur.path / DATABASE
        found = self.input_dir() or next((path for path in self._shared() if _is_named(path / self._name)), None)
        return found / self._name if found else None

    def _shared(self) -> list[Path]:
        """The revisions from when all names in this folder shared one state, newest first."""
        return RevisionStore(self.state_dir.parent)._published()[::-1] if self._name else []

    def _published(self) -> list[Path]:
        """The revisions that are here, oldest first, of whatever name."""
        if not self.graphs.is_dir():
            return []
        found = [p for p in self.graphs.iterdir() if p.is_dir() and _REVISION_NAME.fullmatch(p.name)]
        return sorted(found, key=lambda p: _published_key(p.name))

    def revisions(self) -> list[str]:
        """Published revision names, oldest first."""
        return [path.name for path in self._published() if _database_in(path) in (DATABASE, None) and path.is_dir()]

    def reuse_order(self) -> list[Path]:
        """Where a build may find its result already made: the current state, then the other kept revisions, newest
        first (a switch back to a branch usually returns to a recent build)."""
        cur = self.current()
        first = self.input_dir()
        kept = [self.graphs / name for name in reversed(self.revisions()) if not cur or name != cur.rev]
        return ([first] if first else []) + kept

    # -- writing ------------------------------------------------------------

    def stage(self, seed_from: Path | None = None, seed_db: bool = False, only: Iterable[str] | None = None) -> Path:
        """Create a staging directory, seeded with the previous state's files: all, or ``only`` these, by their names in the folder.

        The database is copied only with ``seed_db`` (incremental builds patch it; a full build writes a new one).
        """
        make_state_dir(self.graphs, ours=not _keeps_itself_out(self.state_dir, self._ours))  # a build reads what git does not ignore
        staging = self.graphs / f"{STAGING_PREFIX}{os.getpid()}-{uuid.uuid4().hex[:8]}"
        staging.mkdir()
        if seed_from is not None and only is not None:
            for name in only:
                if name not in _NOT_SEEDED or (seed_db and name == DATABASE):
                    (staging / name).parent.mkdir(parents=True, exist_ok=True)
                    clone_or_copy(seed_from / name, staging / name)
        elif seed_from is not None and seed_from.is_dir():
            _seed(seed_from, staging, seed_db)
        return staging

    def publish(self, staging: Path, sha: str = "") -> Revision:
        """Move a finished staging directory into place and point CURRENT at it."""
        now = datetime.now(UTC)
        target = self.graphs / f"{now:%Y%m%dT%H%M%S%fZ}-{(sha or 'nogit')[:12]}"
        os.replace(staging, target)
        try:
            return self._point_current(target, sha, now)
        except OSError:  # nobody knows of it
            self.discard(target)
            raise

    def republish(self, revision: Path, sha: str) -> Revision:
        """Point CURRENT at a kept revision again: a switch back to a commit that was built before. It keeps its name,
        so servers that still hold it open need not reload anything but CURRENT."""
        return self._point_current(revision, sha, datetime.now(UTC))

    def _point_current(self, target: Path, sha: str, now: datetime) -> Revision:
        record = {"rev": target.name, "sha": sha, "published_at": now.isoformat()}
        tmp = self.state_dir / f".{CURRENT_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(record, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_dir / CURRENT_FILE)
        return Revision(rev=target.name, path=target, sha=sha, published_at=record["published_at"])

    @staticmethod
    def discard(staging: Path) -> None:
        shutil.rmtree(staging, ignore_errors=True)

    def gc(self, keep: int = DEFAULT_KEEP, spare: Path | None = None) -> list[str]:
        """Delete all but the newest ``keep`` revisions (never CURRENT, nor ``spare``) and leftover staging dirs, and nothing else.

        Call it while holding the build lock, so any staging directory is from a
        crashed build. A revision that cannot be deleted is skipped and retried by the next GC.
        """
        removed: list[str] = []
        cur = self.current()
        names = self.revisions()
        stay = {cur.rev if cur else "", spare.name if spare is not None else ""}
        doomed = [n for n in names[: max(0, len(names) - keep)] if n not in stay and not _waits_for_its_own(self.graphs / n)]
        if self.graphs.is_dir():
            doomed += [p.name for p in self.graphs.iterdir() if _STAGING_NAME.fullmatch(p.name)]
        folders = [self.graphs / name for name in doomed]
        if shared := [path for path in self._shared() if _database_in(path) not in (DATABASE, None) and not _waits_for_its_own(path)]:
            with contextlib.suppress(LinkedState):
                refuse_links(self.state_dir.parent)
                folders += shared
        for folder in folders:
            try:
                shutil.rmtree(folder)
                removed.append(folder.name)
            except OSError:
                continue
        return removed

    @contextlib.contextmanager
    def starting_update(self, wait: UpdateWait) -> Iterator[tuple[int, ...] | None]:
        """Serialize server launches before the child can take build.lock. None means we waited and must compare again.
        Pass the directory to the child and only close it here. If the server dies the child still holds it until exit.
        Where directories cannot be locked, the build lock and revision check still protect publication.
        """
        if wait.remaining <= 0:
            yield ()
            return
        try:
            directory = os.open(self.state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError:
            yield ()
            return
        try:
            waited = False
            while wait.remaining > 0:
                try:
                    fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    waited = True
                    began = time.monotonic()
                    if not self.wait():
                        # A stopped server or child can hold the directory even when no writer is running.
                        time.sleep(min(0.02, wait.remaining))
                        wait.remaining -= time.monotonic() - began
                except OSError:
                    yield None if waited else ()
                    return
                else:
                    yield None if waited else (directory,)
                    return
            # Recompare after the last sleep. The next attempt uses the ordinary writer protocol.
            yield None
        finally:
            os.close(directory)

    def wait(self) -> bool:
        """Wait until no build runs here. Whether one did."""
        try:
            f = open(self.state_dir / LOCK_FILE, "a+")
        except FileNotFoundError:
            return False
        with f:
            try:
                _try_lock(f)
                waited = False
            except OSError:
                _wait_for_lock(f)
                waited = True
            _unlock(f)
        return waited

    @contextlib.contextmanager
    def lock(self, wait: bool = False) -> Iterator[None]:
        """Hold the build lock; where another build has it, ``wait`` for its end or raise BuildLocked. LinkedState
        (:func:`refuse_links`) before anything is written."""
        self.make()
        f = open(self.state_dir / LOCK_FILE, "a+")
        try:
            (_wait_for_lock if wait else _try_lock)(f)
        except OSError as exc:
            f.close()
            raise BuildLocked(f"another build is running in {self.state_dir}") from exc
        try:
            yield
        finally:
            _unlock(f)
            f.close()


def _published_key(name: str) -> str:
    return name  # names start with a UTC timestamp, so they sort by publish time


def _try_lock(f) -> None:
    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _wait_for_lock(f) -> None:
    fcntl.flock(f.fileno(), fcntl.LOCK_EX)


def _unlock(f) -> None:
    with contextlib.suppress(OSError):
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def state_of(db: str | Path) -> Path:
    """The state directory of the graph that a ``--db`` argument names. Nobody else may derive it from the path: a folder
    can hold several graphs, each of a project of its own."""
    db = Path(db)
    return db.parent if db.name == DATABASE else db.with_name(db.name + STATE_DIR)


def folder_of(state_dir: Path) -> Path:
    """The folder that the user named with ``--db``: that of ``one.db``, for ``one.db.code-intel/``."""
    return state_dir.parent if state_dir.name.endswith(STATE_DIR) and state_dir.name != STATE_DIR else state_dir


def resolve_graph(db: str | Path) -> Path:
    """The database file to read for a ``--db`` argument.

    It is in ``<state>/graphs/<CURRENT rev>/`` when the state directory (:func:`state_of`) has a published revision, and
    ``db`` itself otherwise (legacy layout, or a path inside a revision).
    """
    db = Path(db)
    return RevisionStore(state_of(db)).database() or db


def is_a_copy(db: str | Path) -> bool:
    """Whether all that is left of a graph is a copy of its database, which a build of another name carried along when all
    names in a folder shared one state. What lies beside it is of that other graph."""
    database = resolve_graph(db)
    revision = database.parent
    return database.name != DATABASE and _REVISION_NAME.fullmatch(revision.name) is not None and _database_in(revision) != database.name


def graph_dir(db: str | Path) -> Path:
    """The directory holding the graph's files (database, manifest, search indexes) for a ``--db`` argument, or for the
    database that :func:`resolve_graph` gave.

    Readers must not use ``Path(db).parent``: with published revisions, ``<state>/`` holds only
    CURRENT and ``graphs/``, and the files live in ``graphs/<rev>/``. A copy (:func:`is_a_copy`) has no files: this
    is its own state directory then, where none are before its first build.
    """
    database = resolve_graph(db)
    return state_of(database.parents[2] / database.name) if is_a_copy(database) else database.parent


def state_dir_of(db_path: str | Path) -> Path:
    """The state directory a (possibly resolved) database path belongs to."""
    db_path = Path(db_path)
    rev_dir = db_path.parent
    if rev_dir.parent.name == GRAPHS_DIR and (rev_dir.parent.parent / CURRENT_FILE).exists():
        return rev_dir.parent.parent
    return state_of(db_path)
