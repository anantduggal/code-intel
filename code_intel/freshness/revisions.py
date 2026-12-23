"""Graph revisions: every build writes a new directory and publishes it atomically.

Layout of a state directory (default ``.code-intel/``)::

    CURRENT              {"rev", "sha", "published_at"}: the revision readers use; replaced atomically
    build.lock           held by the one build that may run at a time
    graphs/<rev>/        graph.db, graph.pickle, manifest.json, search sidecars, caches
    graphs/.staging-*/   a build in progress, never read

A build never writes into a directory a reader has open, so it no longer
collides with Kuzu's lock (one read-write *or* many read-only holders per
database): servers keep serving the old revision until they reopen. A crash
before publish leaves CURRENT unchanged. Readers resolve CURRENT whenever they
open the graph.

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
import json
import os
import re
import shutil
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

CURRENT_FILE = "CURRENT"
GRAPHS_DIR = "graphs"
LOCK_FILE = "build.lock"
UPDATES_FILE = "freshness.jsonl"
STAGING_PREFIX = ".staging-"
STATE_DIR = ".code-intel"
DEFAULT_KEEP = 3

_REVISION_NAME = re.compile(r"[0-9]{8}T[0-9]{12}Z-[^/\\]{1,12}")  # as ``publish`` gives it
_STAGING_NAME = re.compile(re.escape(STAGING_PREFIX) + r"[0-9]+-[0-9a-f]{8}")  # as ``stage`` gives it

# The database itself is rebuilt by every build; everything else (pickle, manifest,
# search sidecars, embedding and enrichment caches) seeds the next build. The entries
# of a state directory are never seeded: ``--db`` can name a folder that is both.
_NOT_SEEDED = ("graph.db", "graph.db.wal", "graph.db.lock", ".lock", CURRENT_FILE, LOCK_FILE, GRAPHS_DIR)
_DB_FILES = ("graph.db", "graph.db.wal")  # seeded together, or the copy is not the database the pickle describes


def clone_or_copy(src: Path, dst: Path) -> str:
    """Copy ``src`` to the new path ``dst``; a copy-on-write clone where the file system has one.

    Every build starts by copying the published revision into staging: the database for an incremental build (which
    patches it, KuzuAdapter.apply_delta; 83 MB on Django) and the sidecars it reads or extends (pickle, search indexes,
    embedding arrays and caches). APFS ``clonefile`` and Linux ``FICLONE`` (btrfs, XFS, bcachefs) share the blocks
    until they change: on APFS a clone took 0.1-0.3 ms for 1-80 MB, where ``shutil.copy2`` took 150 ms for 80 MB.
    Elsewhere it is a plain copy. A symlink is followed, as by ``shutil.copy2``. Returns "clone" or "copy".
    """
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
            import fcntl

            with open(src, "rb") as s, open(dst, "xb") as d:
                fcntl.ioctl(d.fileno(), 0x40049409, s.fileno())  # FICLONE
            return "clone"
        except OSError:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(dst)
    shutil.copy2(src, dst)
    return "copy"


def _seed(source: Path, staging: Path, with_db: bool) -> None:
    """Copy the previous state's files into staging, as clones where the file system has them."""
    for item in source.iterdir():
        if item.name in _NOT_SEEDED or item.name.startswith(STAGING_PREFIX):
            continue
        if item.is_dir():  # search segments (*.parts)
            shutil.copytree(item, staging / item.name, copy_function=_clone_or_copy_names)
        else:
            clone_or_copy(item, staging / item.name)
    if with_db:
        for name in _DB_FILES:
            if (source / name).is_file():
                clone_or_copy(source / name, staging / name)


def _clone_or_copy_names(src: str, dst: str) -> None:
    """clone_or_copy for ``shutil.copytree``, which passes paths as strings."""
    clone_or_copy(Path(src), Path(dst))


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
        with os.scandir(folders.pop()) as entries:
            for entry in entries:
                if entry.is_symlink():
                    return Path(entry.path)
                if entry.is_dir(follow_symlinks=False):
                    folders.append(Path(entry.path))
    return None


def refuse_links(state_dir: Path) -> None:
    """LinkedState when a link could lead a write out of ``state_dir``. Ask before anything is written there.

    We never make a link in it, but git keeps links, so a repository can bring a ``.code-intel`` that has some. In a
    folder of another name, which the user gave with ``--db``, only what bears our names is asked: the rest is the
    user's own, and so is the folder, which may itself be a link (``/tmp`` is one on macOS).
    """
    places = [state_dir]
    if state_dir.name != STATE_DIR:
        graphs = state_dir / GRAPHS_DIR
        places = [state_dir / name for name in (CURRENT_FILE, LOCK_FILE, UPDATES_FILE)]
        if graphs.is_symlink():
            places = [graphs]
        elif graphs.is_dir():
            places += [p for p in graphs.iterdir() if _REVISION_NAME.fullmatch(p.name) or _STAGING_NAME.fullmatch(p.name)]
    for place in places:
        if link := _link_in(place):
            raise LinkedState(f"{link} is a link, and code-intel writes nothing where a link leads")


@dataclass(frozen=True)
class Revision:
    rev: str
    path: Path
    sha: str
    published_at: str


class RevisionStore:
    """Revisions of one state directory."""

    def __init__(self, state_dir: str | Path) -> None:
        self.state_dir = Path(state_dir)
        self.graphs = self.state_dir / GRAPHS_DIR

    # -- reading ------------------------------------------------------------

    def current(self) -> Revision | None:
        """The published revision, or None (no CURRENT, unreadable, or it names no revision that is there)."""
        try:
            data = json.loads((self.state_dir / CURRENT_FILE).read_text())
            rev = str(data["rev"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        path = self.graphs / rev
        if not _REVISION_NAME.fullmatch(rev) or not path.is_dir():
            return None
        return Revision(rev=rev, path=path, sha=str(data.get("sha", "")), published_at=str(data.get("published_at", "")))

    def input_dir(self) -> Path | None:
        """Where the next build reads its previous state from."""
        cur = self.current()
        return cur.path if cur else None

    def revisions(self) -> list[str]:
        """Published revision names, oldest first."""
        if not self.graphs.is_dir():
            return []
        names = [p.name for p in self.graphs.iterdir() if p.is_dir() and _REVISION_NAME.fullmatch(p.name)]
        return sorted(names, key=_published_key)

    def reuse_order(self) -> list[Path]:
        """Where a build may find its result already made: the current state, then the other kept revisions, newest
        first (a switch back to a branch usually returns to a recent build)."""
        cur = self.current()
        first = self.input_dir()
        kept = [self.graphs / name for name in reversed(self.revisions()) if not cur or name != cur.rev]
        return ([first] if first else []) + kept

    # -- writing ------------------------------------------------------------

    def stage(self, seed_from: Path | None = None, seed_db: bool = False) -> Path:
        """Create a staging directory, seeded with the previous state's files.

        The database is copied only with ``seed_db`` (incremental builds patch it; a full build writes a new one).
        """
        self.graphs.mkdir(parents=True, exist_ok=True)
        staging = self.graphs / f"{STAGING_PREFIX}{os.getpid()}-{uuid.uuid4().hex[:8]}"
        staging.mkdir()
        if seed_from is not None and seed_from.is_dir():
            _seed(seed_from, staging, seed_db)
        return staging

    def publish(self, staging: Path, sha: str = "") -> Revision:
        """Move a finished staging directory into place and point CURRENT at it.

        A top-level ``layer2`` key in the revision's manifest.json (complete / pending,
        written by the Layer-2 stage) is copied into CURRENT, so readers and the watcher
        see it without opening the revision.
        """
        now = datetime.now(UTC)
        target = self.graphs / f"{now:%Y%m%dT%H%M%S%fZ}-{(sha or 'nogit')[:12]}"
        os.replace(staging, target)
        return self._point_current(target, sha, now)

    def republish(self, revision: Path, sha: str) -> Revision:
        """Point CURRENT at a kept revision again: a switch back to a commit that was built before. It keeps its name,
        so servers that still hold it open need not reload anything but CURRENT."""
        return self._point_current(revision, sha, datetime.now(UTC))

    def _point_current(self, target: Path, sha: str, now: datetime) -> Revision:
        record: dict[str, object] = {"rev": target.name, "sha": sha, "published_at": now.isoformat()}
        with contextlib.suppress(OSError, ValueError, AttributeError):
            layer2 = json.loads((target / "manifest.json").read_text()).get("layer2")
            if layer2 is not None:
                record["layer2"] = layer2
        tmp = self.state_dir / f".{CURRENT_FILE}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            json.dump(record, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_dir / CURRENT_FILE)
        return Revision(rev=target.name, path=target, sha=sha, published_at=str(record["published_at"]))

    @staticmethod
    def discard(staging: Path) -> None:
        shutil.rmtree(staging, ignore_errors=True)

    def gc(self, keep: int = DEFAULT_KEEP) -> list[str]:
        """Delete all but the newest ``keep`` revisions (never CURRENT) and leftover staging dirs, and nothing else.

        Call it while holding the build lock, so any staging directory is from a
        crashed build. A revision that cannot be deleted (e.g. a reader has it open
        on Windows) is skipped and retried by the next GC.
        """
        removed: list[str] = []
        cur = self.current()
        names = self.revisions()
        doomed = [n for n in names[: max(0, len(names) - keep)] if not cur or n != cur.rev]
        if self.graphs.is_dir():
            doomed += [p.name for p in self.graphs.iterdir() if _STAGING_NAME.fullmatch(p.name)]
        for name in doomed:
            try:
                shutil.rmtree(self.graphs / name)
                removed.append(name)
            except OSError:
                continue
        return removed

    @contextlib.contextmanager
    def lock(self) -> Iterator[None]:
        """Hold the build lock (non-blocking); raise BuildLocked if another build has it, LinkedState
        (:func:`refuse_links`) before anything is written."""
        refuse_links(self.state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        f = open(self.state_dir / LOCK_FILE, "a+")
        try:
            _try_lock(f)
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
    if os.name == "nt":
        import msvcrt

        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(f) -> None:
    with contextlib.suppress(OSError):
        if os.name == "nt":
            import msvcrt

            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def resolve_graph(db: str | Path) -> Path:
    """The database file to read for a ``--db`` argument.

    ``<state>/graph.db`` resolves to ``<state>/graphs/<CURRENT rev>/graph.db`` when
    the state directory has a published revision, and to itself otherwise (legacy
    layout, or a path inside a revision).
    """
    db = Path(db)
    cur = RevisionStore(db.parent).current()
    return cur.path / db.name if cur else db


def graph_dir(db: str | Path) -> Path:
    """The directory holding the graph's files (pickle, manifest, search indexes) for a ``--db`` argument.

    Readers must not use ``Path(db).parent``: with published revisions, ``<state>/`` holds only
    CURRENT and ``graphs/``, and the files live in ``graphs/<rev>/``.
    """
    return resolve_graph(db).parent


def state_dir_of(db_path: str | Path) -> Path:
    """The state directory a (possibly resolved) database path belongs to."""
    db_path = Path(db_path)
    rev_dir = db_path.parent
    if rev_dir.parent.name == GRAPHS_DIR and (rev_dir.parent.parent / CURRENT_FILE).exists():
        return rev_dir.parent.parent
    return rev_dir
