"""Which routes a request fits: the one rule for tests that request a route and for frontend calls.

Segments align one to one; a trailing ``/`` and the query string are ignored. A written segment equal to the route's
scores above one in a parameter's place, which scores above a computed part on a fixed segment, so ``/orders/recent``
fits ``/orders/recent`` better than ``/orders/{id}``. A route of the request's method fits better than one of any method.
A request of the method "ANY" is one whose method is not known: it fits the routes of all.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from functools import cache
from typing import Generic, TypeVar

ANY = "\0"  # a part of the requested path that is computed when the code runs
OWN_TEXT = 4  # the score of a segment that is the route's own text
SegmentScore = Callable[[str, str], int | None]


@dataclass(frozen=True)
class Route:
    method: str  # "GET", ... or "ANY"
    parts: tuple[str, ...]  # the canonical path's segments; "{name}" is a parameter
    open_prefix: bool = field(default=False, kw_only=True)  # a prefix that could not be read is missing from parts


R = TypeVar("R", bound=Route)


def path_parts(path: str) -> tuple[str, ...]:
    """A path's segments, without the query string, the fragment and empty segments."""
    return tuple(p for p in re.split(r"[?#]", path, maxsplit=1)[0].split("/") if p)


class RouteTable(Generic[R]):
    """The routes of a graph, found by what a request must look like to fit one."""

    def __init__(self, routes: Iterable[R], *, score_segment: SegmentScore | None = None) -> None:
        self.routes = list(routes)
        by_length: dict[int, list[R]] = defaultdict(list)
        opened: list[R] = []
        for route in self.routes:
            (opened if route.open_prefix else by_length[len(route.parts)]).append(route)
        self._all = _RouteGroup(self.routes)
        self._by_length = {length: _RouteGroup(group) for length, group in by_length.items()}
        self._open = _RouteGroup(opened, open_prefix=True)
        self._score_segment = cache(segment_score) if score_segment is None else score_segment
        self._answers: dict[tuple[bool, str, tuple[str, ...]], RouteMatches[R]] = {}

    def best(self, method: str, asked: Sequence[str]) -> list[R]:
        """The routes that fit a request best (none when none fits)."""
        return [route for route, _ in self.matches(method, asked).routes()]

    def best_ends(self, method: str, asked: Sequence[str]) -> list[R]:
        """The routes whose last segments fit what is known of a request whose beginning is not."""
        return [route for route, _ in self.matches(method, asked, ends=True).routes()]

    def matches(self, method: str, asked: Sequence[str], *, ends: bool = False) -> RouteMatches[R]:
        """The best routes in order and which fit a segment of their own text."""
        parts = tuple(asked)
        key = ends, method, parts
        if (held := self._answers.get(key)) is None:
            if ends:
                groups = (self._all,) if parts else ()
            else:
                groups = (self._by_length.get(len(parts)), self._open)
            choices = [result for group in groups if group is not None and (result := group.best(method, parts, self._score_segment))]
            best = max((score for score, _ in choices), default=None)
            held = self._answers[key] = RouteMatches(tuple(matches for score, matches in choices if score == best))
        return held


@dataclass(frozen=True, slots=True)
class _Winners(Generic[R]):
    catalogue: Sequence[R]
    matches: int
    own_text: int


@dataclass(frozen=True, slots=True)
class RouteMatches(Generic[R]):
    """The ordered winners as route sets, without allocating one result for every tied route."""

    groups: tuple[_Winners[R], ...]

    def routes(self, *, with_text_only: bool = False, limit: int | None = None) -> list[tuple[R, bool]]:
        """Read the winners in catalogue order, or return none where too many match."""
        batches = [(group, group.own_text if with_text_only else group.matches) for group in self.groups]
        if limit is not None and sum(mask.bit_count() for _, mask in batches) > limit:
            return []
        found = []
        for group, mask in batches:
            while mask:
                first = mask & -mask
                found.append((group.catalogue[first.bit_length() - 1], bool(group.own_text & first)))
                mask ^= first
        return found


@dataclass(slots=True)
class _PlaceScores:
    checked: int
    by_score: dict[int, int]


@dataclass
class _Place:
    written: dict[str, int] = field(default_factory=dict)
    parameters: dict[str, int] = field(default_factory=dict)
    missing: int = 0
    _scores: dict[str, _PlaceScores] = field(default_factory=dict)

    def groups(self, asked: str) -> Iterator[tuple[str, int]]:
        if ANY in asked:
            yield from self.written.items()
        elif (same := self.written.get(asked)) is not None:
            yield asked, same
        yield from self.parameters.items()

    def scores(self, asked: str, eligible: int, score_segment: SegmentScore) -> dict[int, int]:
        """Which routes receive each score, filling in only texts that the other parts have left possible."""
        if (held := self._scores.get(asked)) is None:
            held = self._scores[asked] = _PlaceScores(self.missing, {0: self.missing} if self.missing else {})
        if remaining := eligible & ~held.checked:
            checked = eligible
            for text, indexes in self.groups(asked):
                if remaining & indexes:
                    checked |= indexes
                    if (score := score_segment(text, asked)) is not None:
                        held.by_score[score] = held.by_score.get(score, 0) | indexes
            held.checked |= checked
        return held.by_score


class _RouteGroup(Generic[R]):
    """Routes in catalogue order. Integers represent sets of their indexes, one bit per route."""

    def __init__(self, routes: list[R], *, open_prefix: bool = False) -> None:
        self.routes = tuple(routes)
        self._open_prefix = open_prefix
        self._places: dict[int, _Place] = {}
        self._by_method: dict[str, int] = defaultdict(int)
        self._by_length: dict[int, int] = defaultdict(int)
        self._through_length: dict[int, int] = {}
        for index, route in enumerate(self.routes):
            bit = 1 << index
            self._by_method[route.method] |= bit
            self._by_length[len(route.parts)] |= bit
        self._all = (1 << len(routes)) - 1

    def _fitting(self, back: int) -> _Place:
        """Group routes by the actual text at this position from their ends."""
        if (held := self._places.get(back)) is None:
            held = self._places[back] = _Place()
            for index, route in enumerate(self.routes):
                bit = 1 << index
                if back >= len(route.parts):
                    if self._open_prefix:
                        held.missing |= bit
                else:
                    text = route.parts[-1 - back]
                    groups = held.parameters if "{" in text else held.written
                    groups[text] = groups.get(text, 0) | bit
        return held

    def _through(self, length: int) -> int:
        if (held := self._through_length.get(length)) is None:
            held = 0
            for size, mask in self._by_length.items():
                if size <= length:
                    held |= mask
            self._through_length[length] = held
        return held

    def best(self, method: str, asked: tuple[str, ...], score_segment: SegmentScore) -> tuple[int, _Winners[R]] | None:
        """Score distinct texts once and carry forward only routes fitting each place."""
        same_method = self._by_method.get(method, 0)
        found = self._all if method == "ANY" else same_method | self._by_method.get("ANY", 0)
        if self._open_prefix:
            found &= self._through(len(asked))
        if not found:
            return None

        shorter = found & ~self._by_length.get(len(asked), 0) if self._open_prefix else 0
        lower = shorter & ~same_method
        higher = found & same_method & ~shorter
        scores = {-1: lower, 0: found & ~(lower | higher), 1: higher}
        own_text = 0
        # A written part can rule out many routes before we look at the texts for a computed part.
        for back, part in sorted(enumerate(reversed(asked)), key=lambda place: ANY in place[1]):
            fitting = self._fitting(back).scores(part, found, score_segment)
            own_text |= fitting.get(OWN_TEXT, 0)
            added: dict[int, int] = {}
            found = 0
            for total, indexes in scores.items():
                for score, matches in fitting.items():
                    if matches := indexes & matches:
                        value = total + score
                        added[value] = added.get(value, 0) | matches
                        found |= matches
            if not found:
                return None
            scores = added

        best = max(score for score, indexes in scores.items() if indexes)
        winners = scores[best]
        return best, _Winners(self.routes, winners, winners & own_text)


def segment_score(want: str, got: str) -> int | None:
    if "{" in want:
        pattern = re.sub(r"\\\{[^}]*\\\}", "[^/]+", re.escape(want))
        return 2 if ANY in got or re.fullmatch(pattern, got) else None
    if ANY not in got:
        return OWN_TEXT if want == got else None
    return 0 if re.fullmatch(".+".join(re.escape(p) for p in got.split(ANY)), want) else None
