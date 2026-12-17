"""BEAT_SOTA A17's paired tests: one implementation for every bar the harness reports (R6, R7).

A17 (2026-12-16, adopted before any R6 data): func@5 is primary and file@5 co-primary, two-sided at alpha 0.05 with
Holm's correction across the two. A pair of configurations is compared task by task: by a paired bootstrap when at
least 10 tasks are discordant (the two differ), else by the exact sign test. A configuration's value on a task is the
median of its runs (agent arms need k >= 3). Which configurations are compared is decided on DEV only.
"""

from __future__ import annotations

import math
import random
from collections import defaultdict
from collections.abc import Callable, Iterable
from statistics import mean, median

ALPHA = 0.05
MIN_DISCORDANT = 10  # fewer discordant tasks than this: the exact sign test, not the bootstrap
MIN_RUNS = 3  # an agent configuration's runs per task
BOOT = 10_000


def task_medians(rows: Iterable[dict], getters: dict[str, Callable[[dict], float | None]]) -> dict[str, dict]:
    """{task: {measure: median over its runs, "runs": n}}; a measure that applies to none of a task's runs is absent."""
    acc: dict = defaultdict(lambda: defaultdict(list))
    for r in rows:
        acc[r["task_id"]]["runs"].append(1.0)
        for k, get in getters.items():
            v = get(r)
            if v is not None:
                acc[r["task_id"]][k].append(float(v))
    return {t: {k: (len(v) if k == "runs" else median(v)) for k, v in ms.items()} for t, ms in acc.items()}


def sign_test_p(wins: int, losses: int) -> float:
    """Exact two-sided sign test over the discordant tasks (ties dropped): P(a split at least this uneven | p = 1/2)."""
    n = wins + losses
    if not n:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(wins, losses) + 1)) / 2**n
    return min(1.0, 2 * tail)


def bootstrap(diffs: list[float], seed: int = 7, boot: int = BOOT) -> tuple[float, float, float]:
    """(CI low, CI high, two-sided p) of the mean paired difference, by resampling tasks."""
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(boot))
    below = sum(m <= 0 for m in means) / boot
    above = sum(m >= 0 for m in means) / boot
    return means[int(0.025 * boot)], means[int(0.975 * boot) - 1], min(1.0, 2 * min(below, above))


def paired_test(ours: dict[str, float], theirs: dict[str, float]) -> dict:
    """ours vs theirs on the tasks both have: the mean difference, and A17's test of it."""
    common = sorted(set(ours) & set(theirs))
    diffs = [ours[t] - theirs[t] for t in common]
    wins, losses = sum(d > 0 for d in diffs), sum(d < 0 for d in diffs)
    out = {
        "tasks": len(common),
        "discordant": wins + losses,
        "wins": wins,
        "losses": losses,
        "delta": mean(diffs) if diffs else float("nan"),
    }
    if wins + losses >= MIN_DISCORDANT:
        lo, hi, p = bootstrap(diffs)
        return {**out, "method": "bootstrap", "ci": [lo, hi], "p": p}
    return {**out, "method": "sign test", "ci": None, "p": sign_test_p(wins, losses)}


def holm(pvalues: dict[str, float]) -> dict[str, float]:
    """Holm's step-down adjusted p-values: reject each hypothesis whose adjusted p is below alpha."""
    order = sorted(pvalues, key=lambda k: pvalues[k])
    adjusted, running = {}, 0.0
    for i, k in enumerate(order):
        running = max(running, min(1.0, (len(order) - i) * pvalues[k]))
        adjusted[k] = running
    return adjusted
