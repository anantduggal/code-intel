"""Wall time for a review. Charge completed work once and reconsider only calls still to start."""

from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TypeVar

_First = TypeVar("_First")
_Second = TypeVar("_Second")


@dataclass(frozen=True)
class Pending:
    """One optional call and its marginal value. Calls in one wave start together."""

    name: str
    seconds: float
    value: float
    wave: str = ""  # by default calls run in sequence


def _wall(calls: Iterable[Pending]) -> tuple[float, dict[str, float]]:
    waves: dict[str, float] = {}
    serial = 0.0
    for call in calls:
        if call.wave:
            waves[call.wave] = max(waves.get(call.wave, 0.0), call.seconds)
        else:
            serial += call.seconds
    return serial + sum(waves.values()), waves


class ReviewClock:
    """A planning deadline shared by the graph, prompt and model passes.

    Start at entry, or supply the time already spent before routing. An overrun never discards
    a completed finding or cancels required work. Callers record each skipped optional call.
    """

    def __init__(self, seconds: float | None, spent_s: float = 0.0) -> None:
        if seconds is not None and (seconds < 0 or not math.isfinite(seconds)):
            raise ValueError("review time budget must be finite and nonnegative")
        if spent_s < 0 or not math.isfinite(spent_s):
            raise ValueError("invalid elapsed review time")
        self._deadline = None if seconds is None else time.perf_counter() + (seconds - spent_s)

    def remaining(self) -> float:
        """Wall seconds left across all passes, including the cost of planning itself."""
        return math.inf if self._deadline is None else max(0.0, self._deadline - time.perf_counter())

    def drop(self, pending: Iterable[Pending]) -> list[str]:
        """Remove least value per second first, keeping input order for ties.

        Re-evaluate the critical path after each cut. A shorter call inside a parallel wave
        is free in wall time until the longer call is removed.
        """
        calls = list(pending)
        for call in calls:
            if not math.isfinite(call.seconds) or call.seconds < 0 or not math.isfinite(call.value):
                raise ValueError(f"invalid review estimate for {call.name}")
        remaining = self.remaining()
        dropped = []
        while True:
            seconds, slowest = _wall(calls)
            if seconds <= remaining:
                return dropped
            candidates = (c for c in calls if c.seconds and c.seconds >= slowest.get(c.wave, 0.0))
            cut = min(candidates, key=lambda c: c.value / c.seconds)
            dropped.append(cut.name)
            calls.remove(cut)


def together(first: Callable[[], _First], second: Callable[[], _Second]) -> tuple[_First, _Second]:
    """Overlap two independent reads, joining both before the caller mutates the report."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(second)
        return first(), pending.result()
