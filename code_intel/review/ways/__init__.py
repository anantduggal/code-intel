"""The ways that lead from a change to a place that it can break, each with the question that has to be asked there. A file of this folder knows
some of them and has one function, ``places(ctx, links)``; :data:`code_intel.review.start.WAYS` lists the files."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Place:
    """Code that the change can break, or that has to follow it. No question, no place: that something is used somewhere is none."""

    path: str
    lines: tuple[int, ...]  # those that decide, in the new state
    question: str  # one line, above the code: what this place may take for granted
    rank: int  # 1: it breaks when the answer is no; 3: it may have to follow; 6: a step further
    of: str = ""  # the id of what is altered
    relies: str = ""  # it relies on the change (one of :mod:`code_intel.review.unread`'s kinds): until it was looked at nobody can say that all is well
    long: int = 1  # so many lines are wanted from the first one on
    claims: str = (
        ""  # what may be wrong there, where the program can say it and does not only show where to look: a lead, which has to be answered
    )
