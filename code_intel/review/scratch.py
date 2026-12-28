"""A review's scratch folder: removed when the review ends, also when the review is stopped or killed. A build has one, too, for what a
type checker writes.

A review extracts both sides of a change into a folder under the temp dir, a few GB on a big repository. Python skips
``finally`` blocks and ``atexit`` on SIGTERM, so every review a job runner stopped on a timeout left its folder behind,
and on a shared machine they filled /tmp. Two guards:

- While a folder exists, and while ``code-intel review`` runs (:func:`stop_is_heard`), SIGTERM raises SystemExit, so the stack
  unwinds and the folder's owner removes it. This holds only when the process left SIGTERM at its default and from the main
  thread: a host's own handler is kept. While something is started that the owner must end, the stop waits until it is noted
  (:func:`stop_waits`).
- Each folder holds an exclusive lock on its ``.lock`` file for its whole life. The kernel drops the lock when the
  process dies, even by SIGKILL or the OOM killer, so the next review can tell a dead folder from a live one: making a
  folder first removes this user's stale ones (:func:`sweep`).
"""

from __future__ import annotations

import fcntl
import logging
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import IO

logger = logging.getLogger(__name__)

PREFIX = "code-intel-review-"
LOCK = ".lock"
REMOVING = "-removing"
# How long a folder nobody holds must have been unchanged before it is removed, by whether it has a lock file. With
# one, a free lock means its process is gone; the minute covers the moment between making a folder and locking it.
# Without one, it was made before folders were locked and may still serve a long run of that older code: a day.
STALE_AFTER_S = {True: 60.0, False: 24 * 3600.0}


@dataclass
class ScratchDir:
    """A folder for one review's files, locked while its process lives; :meth:`remove` deletes it."""

    path: Path
    _lock: IO[bytes] | None
    _armed: bool

    @classmethod
    def create(cls, root: Path | None = None) -> ScratchDir:
        """A new scratch folder under *root* (the temp dir by default), after removing this user's stale ones."""
        parent = Path(root or tempfile.gettempdir())
        sweep(parent)
        path = Path(tempfile.mkdtemp(prefix=PREFIX, dir=parent))  # first: if it fails, nothing is left armed
        return cls(path, _hold(path / LOCK), _TERM.arm())

    def remove(self) -> None:
        """Delete the folder, then let go of its lock and of SIGTERM. A stop, such as a second Ctrl-C, waits until that is done."""
        with stop_waits():
            shutil.rmtree(self.path, ignore_errors=True)
            if self._lock is not None:
                self._lock.close()
                self._lock = None
            if self._armed:
                _TERM.disarm()
                self._armed = False

    def remove_in_background(self) -> None:
        """Hand the snapshot tree and its lock to a separate process."""
        if self._lock is None:
            self.remove()
            return
        with stop_waits():
            root = self.path.absolute()
            try:
                # A closed snapshot must stop serving reads before any of its files are removed.
                root = root.rename(root.with_name(f"{root.name}{REMOVING}"))
                # Keep the lock visible to sweep until the tree is gone. If rm is killed midway, sweep can still recover it.
                entries = [path for path in root.iterdir() if path.name != LOCK]
                child = subprocess.Popen(
                    ["/bin/rm", "-rf", "--", *entries, root],
                    cwd="/",
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    pass_fds=(self._lock.fileno(),),
                )
            except OSError:
                self.path = root
                self.remove()
                return
            self._lock.close()
            self._lock = None
            if self._armed:
                _TERM.disarm()
                self._armed = False
            # A command can exit now. A server that stays up must reap its own children.
            try:
                threading.Thread(target=child.wait, name="snapshot-cleanup", daemon=True).start()
            except RuntimeError:  # the child still needs a wait if the host cannot start a thread
                child.wait()


@contextmanager
def scratch_folder() -> Iterator[Path]:
    """A :class:`ScratchDir` for one block."""
    scratch = ScratchDir.create()
    try:
        yield scratch.path
    finally:
        scratch.remove()


def sweep(root: Path, now: float | None = None) -> list[Path]:
    """Remove this user's scratch folders under *root* that no live process holds (:data:`STALE_AFTER_S`).

    Returns the removed folders."""
    now = time.time() if now is None else now
    stale = [path for path in _own_scratch_dirs(root) if _stale(path, now)]
    for path in stale:
        shutil.rmtree(path, ignore_errors=True)
    if stale:
        logger.info("removed %d stale review scratch folder(s) under %s", len(stale), root)
    return stale


def _own_scratch_dirs(root: Path) -> list[Path]:
    """The scratch folders under *root* this user owns: never another user's, never through a symlink."""
    try:
        with os.scandir(root) as entries:
            return [
                Path(e.path)
                for e in entries
                if e.name.startswith(PREFIX) and e.is_dir(follow_symlinks=False) and e.stat(follow_symlinks=False).st_uid == os.getuid()
            ]
    except OSError:
        return []


def _stale(path: Path, now: float) -> bool:
    lock = path / LOCK
    try:
        age = now - path.stat().st_mtime
    except OSError:
        return False  # removed meanwhile
    has_lock = lock.is_file()
    return age > STALE_AFTER_S[has_lock] and not (has_lock and _held(lock))


def _hold(lock: Path) -> IO[bytes] | None:
    """The lock file, open and exclusively locked for as long as it stays open.

    None where it cannot be held (a full disk, a filesystem without locks): the folder then ages like one
    made before locks, never like one whose process died."""
    try:
        f = open(lock, "wb")  # held open for the folder's life: ScratchDir.remove closes it
    except OSError:
        return None
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        lock.unlink(missing_ok=True)  # a lock file nobody holds would mark this live folder dead
        return None
    return f


def _held(lock: Path) -> bool:
    """Whether a live process holds *lock* (a probe: takes it and gives it straight back when it is free)."""
    try:
        with open(lock, "rb") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except BlockingIOError:
        return True
    except OSError:
        return False  # removed meanwhile, or unreadable: not a live folder's lock
    return False


def _keep(signum: int, _frame: FrameType | None) -> None:
    _TERM.came = signum


def _exit_on_term(signum: int, _frame: FrameType | None) -> None:
    if _TERM.waits:
        _TERM.came = signum
        return
    raise SystemExit(128 + signum)  # 143: a shell's exit status for "stopped by SIGTERM"


@contextmanager
def stop_waits() -> Iterator[None]:
    """A stop that comes inside, also Ctrl-C, is raised at the end. For starting a process and noting it, since between the two nobody else knows
    that it runs, and for ending all that were noted. The signal is not blocked, since a new process would inherit that."""
    if threading.current_thread() is not threading.main_thread() or _TERM.waits:
        yield  # a stop is raised in the main thread only, or it waits already
        return
    _TERM.came = None  # first: a stop from here on is raised at once, or kept
    _TERM.waits = True
    holds = signal.getsignal(signal.SIGINT) is signal.default_int_handler  # else a host's own is there
    if holds:
        signal.signal(signal.SIGINT, _keep)
    try:
        yield
    finally:
        if holds:
            signal.signal(signal.SIGINT, signal.default_int_handler)
        _TERM.waits = False
        if _TERM.came == signal.SIGINT:
            raise KeyboardInterrupt
        if _TERM.came is not None:
            raise SystemExit(128 + _TERM.came)


@contextmanager
def stop_is_heard() -> Iterator[None]:
    """SIGTERM raises SystemExit in this block as while a folder exists: whoever has started a program there, such as a model's, ends it."""
    armed = _TERM.arm()
    try:
        yield
    finally:
        if armed:
            _TERM.disarm()


@dataclass
class _TermGuard:
    """SIGTERM raises SystemExit while at least one armed scratch folder of this process exists, or a block of :func:`stop_is_heard`."""

    live: int = 0
    waits: bool = False  # inside :func:`stop_waits`
    came: int | None = None  # the signal that came there

    def arm(self) -> bool:
        """Install the handler (or count one more folder under it); False when the process's own handler is kept."""
        if threading.current_thread() is not threading.main_thread():
            return False  # only the main thread may set a handler
        if signal.getsignal(signal.SIGTERM) not in (signal.SIG_DFL, _exit_on_term):
            return False
        signal.signal(signal.SIGTERM, _exit_on_term)
        self.live += 1
        return True

    def disarm(self) -> None:
        """One armed folder fewer; the last one puts the default back, unless someone replaced the handler since."""
        self.live -= 1
        main = threading.current_thread() is threading.main_thread()
        if self.live == 0 and main and signal.getsignal(signal.SIGTERM) is _exit_on_term:
            signal.signal(signal.SIGTERM, signal.SIG_DFL)


_TERM = _TermGuard()  # one per process, like the signal disposition it manages
