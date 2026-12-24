"""What the installed packages declare as plug-ins of ours: languages (:mod:`pipeline.languages`) and frameworks
(:mod:`pipeline.frameworks`)."""

from __future__ import annotations

import functools
import os
import sys
import time
from collections.abc import Callable
from importlib import metadata

from pipeline.file_state import CLOCK_TICK_NS

_Folders = tuple[tuple[str, int, int], ...]


def declared(group: str) -> list[metadata.EntryPoint]:
    """The entry points of *group*, in the order of their names. To find them, Python looks through all installed packages, and one review
    asks a dozen times: they are kept until a folder of ``sys.path`` changes, as it does when a package comes or goes. What changed just now
    may be an installation that has not written all its files yet, so what is found then is looked for once more when the folders have
    settled."""
    folders = _folders()
    settled = all(changed < time.time_ns() - CLOCK_TICK_NS for _, _, changed in folders)
    return sorted(_kept(folders, settled)(group=group), key=lambda e: e.name)


@functools.lru_cache(maxsize=1)
def _kept(_folders: _Folders, _settled: bool) -> Callable[..., metadata.EntryPoints]:
    return metadata.entry_points().select  # all that Python 3.11 has in common with the later ones


def _folders() -> _Folders:
    """Where Python looks for packages, each with what tells it from another state of itself (zeros: it is not there)."""
    out: list[tuple[str, int, int]] = []
    for place in sys.path:
        try:
            found = os.stat(place or ".")
        except OSError:
            out.append((place, 0, 0))
        else:
            out.append((place, found.st_ino, found.st_mtime_ns))
    return tuple(out)
