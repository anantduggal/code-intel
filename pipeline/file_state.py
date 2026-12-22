"""What a build read from each source file: enough to tell later, without git, whether the file changed since."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from pathlib import Path
from typing import NamedTuple

# A file written again within its clock's tick keeps its stamp. Two seconds covers the coarsest clock in use (FAT, some
# network shares), so a stamp this fresh is not kept, and the next build compares the digest instead.
_CLOCK_TICK_NS = 2_000_000_000


class FileState(NamedTuple):
    """A file's stamp (all zeros when it was too fresh to trust) and the digest of its bytes, or one of the words below."""

    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    sha256: str


MISSING = FileState(0, 0, 0, 0, "missing")  # looked for where git would not show it coming
FOLDER = FileState(0, 0, 0, 0, "folder")  # one that git ignores, at a path looked for
_ASIDE = "aside: "
_IGNORED = "ignored: "
_OUTSIDE = "outside: "


def aside(state: FileState, ignored: bool) -> FileState:
    """The state of a file that a stage looked for, and that git does not hold or the walk leaves out: not equal to that
    of the same bytes once git holds the file, the walk takes it, or git starts or stops to ignore it."""
    return state._replace(sha256=(_IGNORED if ignored else _ASIDE) + state.sha256)


def as_read(state: FileState | None) -> FileState | None:
    """The file's own state, whether it was put aside or not; None for one that keeps no digest (:func:`outside`)."""
    if state is None or state.sha256.startswith(_OUTSIDE):
        return None
    return state._replace(sha256=state.sha256.removeprefix(_ASIDE).removeprefix(_IGNORED))


def is_source(state: FileState) -> bool:
    """Whether git held the file and the build read it, as a source file or as one that no language owns."""
    return state not in (MISSING, FOLDER) and not state.sha256.startswith((_ASIDE, _IGNORED, _OUTSIDE))


def outside(path: Path, read: FileState | None) -> FileState | None:
    """The state of a file that a link takes out of the repository: told by its stamp, since a digest would keep something
    of a text that is not the repository's. ``read``: its state when a stage asked for it, if one did. One too fresh for
    its stamp to be trusted equals no other."""
    now = time.time_ns()
    stamp = _stamp(path) if read is None else read[:4]
    if stamp is None:
        return None
    if not any(stamp) or max(stamp[2:]) > now - _CLOCK_TICK_NS:
        stamp = (0, 0, 0, now)
    return FileState(0, 0, 0, 0, _OUTSIDE + " ".join(map(str, stamp)))


def _stamp(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    return (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns) if stat.S_ISREG(info.st_mode) else None


def file_state(path: Path, stored: FileState | None = None) -> FileState | None:
    """The state of the file at ``path``, links followed; None when there is no regular file.

    A file whose stamp is still ``stored``'s is not read again.
    """
    now = time.time_ns()  # before the stamp is taken: a write after this moment must not look old
    stamp = _stamp(path)
    if stamp is None:
        return None
    if stored is not None and stamp == stored[:4]:
        return stored
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        digest = "unreadable"  # there, as the file walk sees it, but never equal to a state that was read
    if digest == "unreadable" or max(stamp[2:]) > now - _CLOCK_TICK_NS:
        stamp = (0, 0, 0, 0)
    return FileState(*stamp, digest)
