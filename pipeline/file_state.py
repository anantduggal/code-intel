"""What a build read from each source file: enough to tell later, without git, whether the file changed since."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from pathlib import Path
from typing import NamedTuple, overload

# A file written again within its clock's tick keeps its stamp. Two seconds covers the coarsest clock in use (FAT, some
# network shares), so a stamp this fresh is not kept, and the next build compares the digest instead.
CLOCK_TICK_NS = 2_000_000_000


class FileState(NamedTuple):
    """A file's stamp (all zeros when it was too fresh to trust) and the digest of its bytes, or one of the words below."""

    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    sha256: str
    language: str = ""  # that the first line of a file without an ending names (pipeline.languages.of_file)


MISSING = FileState(0, 0, 0, 0, "missing")  # looked for where git would not show it coming
FOLDER = FileState(0, 0, 0, 0, "folder")  # one at a path looked for that git does not list: ignored, or empty
UNREAD = FileState(0, 0, 0, 0, "unread")  # there, and never opened: behind a link not to follow, or asked for only whether it is there
MIXED = FileState(0, 0, 0, 0, "mixed")  # it changed while the build ran, and stages may have seen different texts: equal to no file
_ASIDE = "aside: "
_IGNORED = "ignored: "
_UNPARSED = "unparsed: "


def aside(state: FileState, ignored: bool) -> FileState:
    """The state of a file that a stage looked for, and that git does not hold or the walk leaves out: not equal to that
    of the same bytes once git holds the file, the walk takes it, or git starts or stops to ignore it."""
    return state._replace(sha256=(_IGNORED if ignored else _ASIDE) + as_read(state).sha256)


@overload
def as_read(state: FileState) -> FileState: ...
@overload
def as_read(state: None) -> None: ...
def as_read(state: FileState | None) -> FileState | None:
    """The file's own state, whether it was put aside or not."""
    return state and state._replace(sha256=state.sha256.removeprefix(_ASIDE).removeprefix(_IGNORED).removeprefix(_UNPARSED))


def unparsed(state: FileState) -> FileState:
    """The state of a source file that has a File node and nothing more: Python itself cannot read it."""
    return state._replace(sha256=_UNPARSED + as_read(state).sha256)


def is_unparsed(state: FileState) -> bool:
    return state.sha256.startswith(_UNPARSED)


def as_known(state: FileState, stored: FileState | None) -> FileState:
    """``state``, and that Python cannot read this text, where the build that ``stored`` is from found so."""
    return unparsed(state) if stored is not None and is_unparsed(stored) and as_read(stored).sha256 == state.sha256 else state


def was_read(state: FileState | None, ignored: bool) -> bool:
    """Whether a stage read the file while git did not hold it, and it was ignored or not, as it is now."""
    read = as_read(state)
    return read not in (None, MISSING, FOLDER, UNREAD) and state == aside(read, ignored)


def is_source(state: FileState) -> bool:
    """Whether git held the file and the build read it, as a source file or as one that no language owns."""
    return state not in (MISSING, FOLDER, UNREAD) and not state.sha256.startswith((_ASIDE, _IGNORED))


def stamp(path: str | Path) -> tuple[int, int, int, int] | None:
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
    found = stamp(path)
    if found is None:
        return None
    if stored is not None and found == stored[:4]:
        return stored
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        digest = "unreadable"  # there, as the file walk sees it, but never equal to a state that was read
    if digest == "unreadable" or max(found[2:]) > now - CLOCK_TICK_NS:
        found = (0, 0, 0, 0)
    return FileState(*found, digest)
