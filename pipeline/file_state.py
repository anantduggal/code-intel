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
    """A file's stamp (all zeros when it was too fresh to trust) and the digest of its bytes."""

    inode: int
    size: int
    mtime_ns: int
    ctime_ns: int
    sha256: str


def file_state(path: Path, stored: FileState | None = None) -> FileState | None:
    """The state of the file at ``path``, links followed; None when there is no regular file.

    A file whose stamp is still ``stored``'s is not read again.
    """
    now = time.time_ns()  # before the stamp is taken: a write after this moment must not look old
    try:
        info = os.stat(path)
    except (OSError, ValueError):
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    stamp = (info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if stored is not None and stamp == stored[:4]:
        return stored
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        digest = "unreadable"  # there, as the file walk sees it, but never equal to a state that was read
    if digest == "unreadable" or max(info.st_mtime_ns, info.st_ctime_ns) > now - _CLOCK_TICK_NS:
        stamp = (0, 0, 0, 0)
    return FileState(*stamp, digest)
