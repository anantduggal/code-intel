"""Which of today's symbols lost the lines a diff removed.

git places a removed line after a line of the new side, and that line often ends the symbol before the one that is gone.
So a removed line counts in the innermost symbol that was around it and is still there: a removed method's lines count in
its class, a removed function's in nothing. Lines replaced by lines of a new symbol are its old text (a rename).
"""

from __future__ import annotations

from collections import Counter
from pathlib import Path

from code_intel.advanced.resolve import NodeInfo
from code_intel.constants import NodeKind
from code_intel.review.linemap import Diff, Hunk
from code_intel.review.touched import OldFile, old_files

#: Kinds only a full build finds, so the old side has none: the lines on both sides of the gap say whether it is in one.
_BUILD_ONLY = frozenset({NodeKind.CONSTANT, NodeKind.ENDPOINT})


def losses(repo: Path, diff: Diff, by_file: dict[str, list[NodeInfo]]) -> Counter[str]:
    """Symbol id -> how many lines it lost, for the symbols ``by_file`` has at the diff's new side."""
    lost: Counter[str] = Counter()
    was = old_files(repo, diff)
    for f in diff.files:
        path = f.new_path or ""
        here = {n.id: n for n in by_file.get(path, [])}
        if not here or path not in was:
            continue
        for h in f.hunks:
            now = [n for n in here.values() if _holds(n, h)]
            for line in h.removed:
                if owner := _owner(was[path], line, here, path, now):
                    lost[owner.id] += 1
    return lost


def _owner(old: OldFile, line: int, here: dict[str, NodeInfo], path: str, now: list[NodeInfo]) -> NodeInfo | None:
    """The innermost of: the symbols that were around the line and are still there; among ``now``, those around the hunk
    today, the ones only a build finds; and, when the symbol the line was in is gone, the new ones."""
    around = old.around[line]
    gone = bool(around) and path + around[-1] not in here
    owners = [here[path + place] for place in around if path + place in here]
    owners += [n for n in now if n.kind in _BUILD_ONLY or (gone and n.id.removeprefix(path) not in old.places)]
    return min(owners, key=_length, default=None)


def _holds(n: NodeInfo, h: Hunk) -> bool:
    """Whether the hunk is inside *n* on the new side. A pure deletion is after ``new_start``, so the next line is too."""
    start = n.start_line or 0
    return start <= h.new_start and h.new_start + (0 if h.new_len else 1) <= (n.end_line or start)


def _length(n: NodeInfo) -> int:
    return (n.end_line or n.start_line or 0) - (n.start_line or 0)
