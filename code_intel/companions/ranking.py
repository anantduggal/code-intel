"""Rank files to inspect using small co-edits and matching filenames."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from math import sqrt
from pathlib import PurePosixPath


@dataclass(frozen=True)
class Change:
    """One first-parent diff, newest first in a history window."""

    commit: str
    paths: frozenset[str]


@dataclass(frozen=True)
class Companion:
    """Evidence for a suggestion, including a commit a developer can inspect."""

    path: str
    sources: list[str]
    together: int
    example: str | None
    same_name: list[str]


def _name(path: str) -> str:
    stem = PurePosixPath(path).stem.lower().replace("-", "_")
    return stem.removeprefix("test_").removesuffix("_test")


def _matches(seeds: set[str], tracked: set[str]) -> dict[str, list[str]]:
    # A name shared by many files (e.g. index) is poor evidence on its own.
    wanted: dict[str, list[str]] = defaultdict(list)
    for path in sorted(seeds):
        wanted[_name(path)].append(path)
    groups: dict[str, list[str]] = defaultdict(list)
    for path in tracked:
        name = _name(path)
        if name in wanted:
            groups[name].append(path)
    return {path: wanted[name] for name, paths in groups.items() if len(paths) <= 8 for path in paths if path not in seeds}


def rank(seeds: set[str], tracked: set[str], history: Iterable[Change], limit: int = 3, *, min_shared: int = 0) -> list[Companion]:
    """Suggest tracked paths outside the change. Each historical diff votes at most once per candidate."""
    matches = _matches(seeds, tracked)
    edits: Counter[str] = Counter()
    votes: Counter[str] = Counter()
    weight: dict[str, float] = defaultdict(float)
    sources: dict[str, set[str]] = defaultdict(set)
    examples: dict[str, str] = {}
    for change in history:
        if len(change.paths) > 20:
            continue
        edits.update(change.paths)
        overlap = change.paths & seeds
        if not overlap:
            continue
        for path in (change.paths - seeds) & tracked:
            votes[path] += 1
            weight[path] += 1 / (len(change.paths) - 1)
            sources[path].update(overlap)
            examples.setdefault(path, change.commit)

    def priority(path: str) -> tuple[float, int, str]:
        # Discount ubiquitous files without discarding a frequently edited changelog.
        strength = weight[path] / sqrt(1 + edits[path])
        return (-(strength + (path in matches)), -votes[path], path)

    eligible = (path for path in votes.keys() | matches.keys() if votes[path] >= min_shared)
    return [
        Companion(path, sorted(sources[path]), votes[path], examples.get(path), matches.get(path, []))
        for path in sorted(eligible, key=priority)[:limit]
    ]
