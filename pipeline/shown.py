"""What two versions of a file show to other files, compared (:mod:`pipeline.py_shown`, :mod:`pipeline.ts_shown`)."""

from __future__ import annotations

from collections import Counter
from collections.abc import Sequence


def came_or_went(before: Sequence[str], after: Sequence[str]) -> list[str]:
    """The statements that only one version has. Where the others stand in another order, all from the first difference to the last: one
    may give a name another value for those behind it."""
    gone, new = Counter(before), Counter(after)
    both = gone & new
    if _those(before, both) == _those(after, both):
        return [*((gone - both).elements()), *((new - both).elements())]
    first = _alike(before, after)
    last = _alike(before[first:][::-1], after[first:][::-1])
    return [*before[first : len(before) - last], *after[first : len(after) - last]]


def _those(statements: Sequence[str], wanted: Counter[str]) -> list[str]:
    left, found = wanted.copy(), []
    for statement in statements:
        if left[statement] > 0:
            left[statement] -= 1
            found.append(statement)
    return found


def _alike(one: Sequence[str], other: Sequence[str]) -> int:
    """How many stand at the beginning of both."""
    return next((at for at, (a, b) in enumerate(zip(one, other, strict=False)) if a != b), min(len(one), len(other)))
