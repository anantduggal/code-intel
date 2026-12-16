"""Paired comparison on the union of independently graded claims, with files as sampling units."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from random import Random

from eval.dead.polyglot.declarations import Claim
from eval.dead.polyglot.deletion import Verdict


@dataclass(frozen=True)
class Score:
    """Recall is conditional on the graded pool. An empty denominator is undefined."""

    hits: int
    claims: int
    dead: int

    @property
    def precision(self) -> float | None:
        """Charge unsure and unused library exports against a tool claiming safe deletion."""
        return self.hits / self.claims if self.claims else None

    @property
    def recall(self) -> float | None:
        """Share of all verified deletions found."""
        return self.hits / self.dead if self.dead else None

    @property
    def f1(self) -> float | None:
        """Harmonic mean, undefined when the pool has no positives."""
        return 2 * self.hits / (self.claims + self.dead) if self.dead else None


@dataclass(frozen=True)
class Comparison:
    """The paired effect is candidate F1 minus competitor F1."""

    candidate: Score
    competitor: Score
    shared_hits: int
    files: int
    interval: tuple[float, float] | None


def _score(flags: set[Claim], dead: set[Claim]) -> Score:
    return Score(len(flags & dead), len(flags), len(dead))


def _interval(rows: list[tuple[int, ...]], seed: int, draws: int) -> tuple[float, float] | None:
    if len(rows) < 2 or not any(row[0] for row in rows):
        return None
    rng = Random(seed)
    differences = []
    for _ in range(draws):
        sampled = rng.choices(rows, k=len(rows))
        dead, n_a, hits_a, n_b, hits_b = map(sum, zip(*sampled, strict=True))
        # Keep empty resamples neutral rather than silently conditioning on a positive draw.
        delta = 2 * hits_a / (dead + n_a) - 2 * hits_b / (dead + n_b) if dead else 0.0
        differences.append(delta)
    differences.sort()
    return differences[draws // 40], differences[-1 - draws // 40]


def compare(
    verdicts: Iterable[Verdict], candidate: set[Claim], competitor: set[Claim], *, seed: int = 20261216, draws: int = 10000
) -> Comparison:
    """Compare two arms against the same unique verdicts, which can include third-party discoveries."""
    if draws < 40:
        raise ValueError("At least 40 draws are required")
    pool: set[Claim] = set()
    dead: set[Claim] = set()
    groups: dict[str, set[Claim]] = defaultdict(set)
    for item in verdicts:
        if item.claim in pool:
            raise ValueError(f"Duplicate verdict for {item.claim}")
        pool.add(item.claim)
        groups[item.claim.file].add(item.claim)
        if item.label == "dead":
            dead.add(item.claim)
    if (candidate | competitor) - pool:
        raise ValueError("Every claim must have a verdict, including unmapped claims")
    rows = []
    for name in sorted(groups):
        group = groups[name]
        a = _score(candidate & group, dead & group)
        b = _score(competitor & group, dead & group)
        rows.append((a.dead, a.claims, a.hits, b.claims, b.hits))
    return Comparison(
        _score(candidate, dead), _score(competitor, dead), len(candidate & competitor & dead), len(rows), _interval(rows, seed, draws)
    )
