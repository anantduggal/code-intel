"""Which routes a request fits: the one rule for tests that request a route and for frontend calls.

Segments align one to one; a trailing ``/`` and the query string are ignored. A written segment equal to the route's
scores above one in a parameter's place, which scores above a computed part on a fixed segment, so ``/orders/recent``
fits ``/orders/recent`` better than ``/orders/{id}``. A route of the request's method fits better than one of any method.
A request of the method "ANY" is one whose method is not known: it fits the routes of all.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Generic, TypeVar

ANY = "\0"  # a part of the requested path that is computed when the code runs
OWN_TEXT = 4  # the score of a segment that is the route's own text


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

    def __init__(self, routes: Iterable[R]) -> None:
        self.routes = list(routes)
        self._by_length: dict[int, list[R]] = defaultdict(list)
        self._open: list[R] = []  # fit longer requests too
        self._by_segment: dict[tuple[int, int], dict[str | None, set[int]]] = {}  # see `_fitting`
        for route in self.routes:
            (self._open if route.open_prefix else self._by_length[len(route.parts)]).append(route)

    def best(self, method: str, asked: Sequence[str]) -> list[R]:
        """The routes that fit a request best (none when none fits)."""
        near = [
            *self._having(asked, self._by_length.get(len(asked), []), len(asked)),
            *(r for r in self._open if len(r.parts) <= len(asked)),
        ]
        return _best(near, method, asked)

    def best_ends(self, method: str, asked: Sequence[str]) -> list[R]:
        """The routes whose last segments fit best what is known of a request whose beginning is not."""
        if not asked:
            return []
        return _best([r for r in self._having(asked, self.routes, -1) if len(r.parts) >= len(asked)], method, asked)

    def _having(self, asked: Sequence[str], routes: list[R], length: int) -> list[R]:
        """Those of the ``routes``, all or those of one *length*, that have each written segment of a request in its place, or a parameter
        there: a large project has thousands of routes, and of requests."""
        found: set[int] | None = None
        for back, part in enumerate(reversed(asked)):
            if ANY in part:
                continue
            fitting = self._fitting(length, back, routes)
            fits = fitting.get(part, set()) | fitting.get(None, set())
            found = fits if found is None else found & fits
        return routes if found is None else [routes[n] for n in sorted(found)]

    def _fitting(self, length: int, back: int, routes: list[R]) -> dict[str | None, set[int]]:
        """By the segment that is *back* from the last one, None for a parameter: the places of the routes."""
        if (held := self._by_segment.get((length, back))) is None:
            held = self._by_segment[length, back] = defaultdict(set)
            for n, route in enumerate(routes):
                if len(route.parts) > back:
                    held[None if "{" in route.parts[-1 - back] else route.parts[-1 - back]].add(n)
        return held


def _best(routes: Iterable[R], method: str, asked: Sequence[str]) -> list[R]:
    scored = [(s, r) for r in routes if (s := _score(r, method, asked)) is not None]
    best = max((s for s, _ in scored), default=None)
    return [r for s, r in scored if s == best]


def _score(route: Route, method: str, asked: Sequence[str]) -> int | None:
    """How well a request fits a route, last segments first: per segment 4 for the route's own text, 2 for a parameter's
    place, 0 for a computed part on fixed text; +1 for the request's own method. A route whose prefix could not be read
    fits a request's last segments, 1 lower than a full fit. None when they do not fit."""
    extra = len(asked) - len(route.parts)
    if (method != "ANY" and route.method not in (method, "ANY")) or (extra > 0 and not route.open_prefix):
        return None
    total = (1 if route.method == method else 0) - (1 if extra > 0 else 0)
    for want, got in zip(reversed(route.parts), reversed(asked), strict=False):
        fit = segment_score(want, got)
        if fit is None:
            return None
        total += fit
    return total


def segment_score(want: str, got: str) -> int | None:
    if "{" in want:
        pattern = re.sub(r"\\\{[^}]*\\\}", "[^/]+", re.escape(want))
        return 2 if ANY in got or re.fullmatch(pattern, got) else None
    if ANY not in got:
        return OWN_TEXT if want == got else None
    return 0 if re.fullmatch(".+".join(re.escape(p) for p in got.split(ANY)), want) else None
