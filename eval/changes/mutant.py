"""A wrong ``changes`` that ``check.py`` must catch: each added line counts in the outermost symbol around it.

    python eval/changes/mutant.py .code-intel/graph.db REPO SINCE [MAX_TARGETS]

It takes check.py's arguments and runs check.py, with one function of ``changes`` replaced. ``changes`` counts a
line in the innermost symbol around it (a method, not its class); this copy counts it in the outermost. A checker
that passed this would not catch a wrong mapping, so it must report differences and exit 1. On django 8d9901c,
since 2024-07-01, with a maximum of 200 targets (211 with the renames' targets): 63 differed, measured when removed lines
were counted by the same function.
"""

from __future__ import annotations

import runpy
from collections import defaultdict
from pathlib import Path

import code_intel.advanced.changes as changes
from code_intel.review.linemap import FileDiff, LineIndex


def _outermost(f: FileDiff, index: LineIndex, counts: defaultdict[str, list[int]]) -> None:
    """``changes._count`` with the wrong owner: the first span that holds the line, the outermost."""
    for line in f.added_lines:
        if owners := index.owners(line):
            counts[owners[0]][0] += 1


if __name__ == "__main__":
    changes._count = _outermost  # the one change that makes the mutant
    runpy.run_path(str(Path(__file__).with_name("check.py")), run_name="__main__")
