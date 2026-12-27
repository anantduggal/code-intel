"""The ways that lead from a change to a place that it can break, each with the question that has to be asked there. A file of this folder knows
some of them and has one function, ``places(ctx, links)``; :data:`code_intel.review.start.WAYS` lists the files."""

from __future__ import annotations

from dataclasses import dataclass

#: How a place relies on the change.
BREAKS = "not fitting what is changed"
RELIES = "relying on what is changed"
READS = "reading what the changed lines set"
OVERRIDES = "overriding what is changed"
CALLED = "called in another way now"
SAYS = "saying a name or a text that the change takes away"
SHAPE = "of the same shape as a class that got something new"


@dataclass(frozen=True)
class Place:
    """Code that the change can break, or that has to follow it. No question, no place: that something is used somewhere is none."""

    path: str
    lines: tuple[int, ...]  # those that decide, in the new state
    question: str  # one line: what this place may take for granted
    rank: int  # 1: it breaks when the answer is no; 3: it may have to follow; 6: a step further
    of: str = ""  # the id of what is altered
    relies: str = ""  # how it relies on the change, in one of the words above; "" where it only may have to follow
    claims: str = (
        ""  # what may be wrong there, where the program can say it and does not only show where to look: a lead, which has to be answered
    )
