"""Replay staged edits from public history. See docs/companions.md for the frozen protocol."""

from __future__ import annotations

import argparse
import json
import random
from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from code_intel.advanced.gitutil import run_git
from code_intel.companions.history import WINDOW, history
from code_intel.companions.ranking import Change, rank

PINS = {
    "click": "874ca2bc1c30d93a4ac6e36a15ed685eafe89097",
    "rich": "43d3b04725ab9731727fb1126e35980c62f32377",
    "django": "2d4add11fd57b05f7ea48e8b3e89e743c9871aa3",
}
POSITIONS = 300
SEED = 105


@dataclass
class Trial:
    """Keep paths for diagnosing every loss, including abstentions."""

    project: str
    position: int
    commit: str
    seeds: list[str]
    hidden: str | None
    frequency: list[str]
    pairs: list[str]
    suggestions: list[str]
    repeated: list[str]
    reason: str


def _targets(repo: Path, pin: str) -> Iterator[tuple[int, str, str, set[str]]]:
    # Keep merges in the positional count, but score only pure edits with one parent.
    log = run_git(repo, "log", "--first-parent", "--format=%x00%H %P", "--name-status", "--no-renames", "-z", f"-{POSITIONS}", pin, "--")
    for index, record in enumerate(log[1:-1].split("\0\0")):
        header, _, body = record.partition("\0")
        refs = header.split()
        fields = body.removeprefix("\n").split("\0")
        if len(refs) == 2 and 2 <= len(fields) <= 20 and set(fields[::2]) == {"M"}:
            yield index, refs[0], refs[1], set(fields[1::2])


def _controls(past: list[Change], seeds: set[str], candidates: set[str]) -> tuple[list[str], list[str], Counter[str]]:
    frequency: Counter[str] = Counter()
    pairs: Counter[str] = Counter()
    for change in past:
        if len(change.paths) <= 20:
            frequency.update(change.paths)
            if change.paths & seeds:
                pairs.update(change.paths)

    def top(counts: Counter[str]) -> list[str]:
        return sorted(counts.keys() & candidates, key=lambda path: (-counts[path], path))[:3]

    return top(frequency), top(pairs), pairs


def _outcome(hidden: str | None, suggestions: list[str], counts: Counter[str]) -> str:
    if hidden is None:
        return "single"
    if hidden in suggestions:
        return "hit"
    return "co-edit outranked" if hidden in counts else "no eligible co-edit"


def replay(project: str, repo: Path, *, offset: int = 0) -> list[Trial]:
    """Mask one edit per qualifying multi-file commit and keep singles as a noise control."""
    rng = random.Random(SEED)
    pin = PINS[project] + (f"~{offset}" if offset else "")
    changes = history(repo, pin, POSITIONS + WINDOW)
    trials: list[Trial] = []
    for index, sha, parent, paths in _targets(repo, pin):
        past = changes[index + 1 : index + 1 + WINDOW]
        assert changes[index].commit == sha and past[0].commit == parent
        tracked = set(run_git(repo, "ls-tree", "-r", "--name-only", "-z", parent).rstrip("\0").split("\0"))
        assert paths <= tracked and paths == changes[index].paths
        hidden = rng.choice(sorted(paths)) if len(paths) > 1 else None
        if hidden:
            paths.remove(hidden)
        candidates = tracked - paths
        frequency, pairs, counts = _controls(past, paths, candidates)
        suggestions = [row.path for row in rank(paths, candidates, past)]
        repeated = [row.path for row in rank(paths, candidates, past, min_shared=2)]
        reason = _outcome(hidden, suggestions, counts)
        trials.append(Trial(project, index, sha, sorted(paths), hidden, frequency, pairs, suggestions, repeated, reason))
    return trials


def _interval(rows: list[Trial], control: str, arm: str = "suggestions") -> tuple[float, float]:
    # Sample ten-position blocks within each repo so adjacent release edits tend to travel together.
    groups: dict[str, list[list[int]]] = defaultdict(lambda: [[] for _ in range(POSITIONS // 10)])
    for row in rows:
        groups[row.project][row.position // 10].append(int(row.hidden in getattr(row, arm)) - int(row.hidden in getattr(row, control)))
    rng = random.Random(SEED)
    draws: list[float] = []
    for _ in range(10000):
        sample = [d for blocks in groups.values() for block in rng.choices(blocks, k=len(blocks)) for d in block]
        if sample:
            draws.append(sum(sample) / len(sample))
    draws.sort()
    return round(draws[int(0.025 * len(draws))], 4), round(draws[int(0.975 * len(draws))], 4)


def _repeated(trials: list[Trial]) -> None:
    hits = sum(row.hidden in row.repeated for row in trials)
    noise = sum(row.hidden is None and bool(row.repeated) for row in trials)
    print("min-shared 2", hits, "hits, singles with suggestions", noise)


def report(trials: list[Trial]) -> None:
    """Print denominators, paired differences, noise and miss categories."""
    rows = [r for r in trials if r.hidden]
    noise = sum(r.hidden is None and bool(r.suggestions) for r in trials)
    print("multi", len(rows), "single", len(trials) - len(rows), "singles with suggestions", noise)
    _repeated(trials)
    if not rows:
        return
    for arm in ("frequency", "pairs"):
        hits = sum(r.hidden in getattr(r, arm) for r in rows)
        print(arm, hits, "hits, suggestions minus control 95% CI", _interval(rows, arm))
    print("suggestions", Counter(r.reason for r in rows), "abstained", sum(not r.suggestions for r in rows))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in PINS:
        parser.add_argument(f"--{name}", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    all_trials: list[Trial] = []
    with args.output.open("x") as out:
        for name in PINS:
            if root := getattr(args, name):
                print(name, PINS[name])
                batch = replay(name, root)
                for trial in batch:
                    print(json.dumps(asdict(trial)), file=out)
                report(batch)
                all_trials.extend(batch)
    if len({r.project for r in all_trials}) > 1:
        print("pooled")
        report(all_trials)
