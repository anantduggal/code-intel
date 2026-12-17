"""Issue-localization scoring: gold sets, ranked node ids folded to files / modules / functions, Acc@k, MRR, bootstrap.

The definitions follow LocAgent's evaluator (arXiv 2503.09089), so numbers here compare with its published tables, with
the two fixes its scorer leaves to the caller:

- Gold from ``edit_functions`` (``path:Qualified.name``): file = the path; module = ``path:TopLevelName``; function =
  ``path:Qualified.name``. LocAgent's sets write a constructor as its class, so by default a trailing ``.__init__``
  is stripped on both sides (``constructors_as_class``); the multi-language sets write it as a method (A11R-2).
- Predictions: node ids (``path:Qualified.name:Kind``) folded to files, modules and functions by FIRST occurrence (the
  max-score rollup), each list deduplicated. LocAgent's scorer takes predictions as given: a duplicate counts twice,
  and ``Class.__init__`` never equals a ``Class`` gold.
- Acc@k: success iff ``|top_k ∩ gold| == min(|gold|, k)``. A task with an empty gold is left out of the denominator;
  a task with no prediction (or a timeout) is a miss.
- Gold for sets without ``edit_functions`` comes from the patch (``gold_from_patch``): the existing definitions whose
  lines the patch deletes, or inside which it adds lines; the innermost definition wins. Added definitions and lines
  outside every definition do not count.
"""

from __future__ import annotations

import math
import random
import re
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from itertools import accumulate

#: The k values reported for each level (LocAgent's Lite set uses file 1/3/5, module 5/10, function 5/10).
K: dict[str, tuple[int, ...]] = {"file": (1, 3, 5, 10), "module": (5, 10), "func": (1, 5, 10)}
LEVELS = ("file", "module", "func")
#: Definitions a gold can name: functions and methods (TS/JS hooks and components are functions), and class-like
#: containers (Go types, Java / TS interfaces, Rust traits, enums), as the multi-language golds count them. Django's
#: indexes hold none of the last four kinds; a TS type alias is no gold entity.
_DEF_KINDS = frozenset({"Function", "Method", "Class", "Interface", "Enum", "Hook", "Component"})


@dataclass
class Gold:
    """What a task's fix touches, per level, each list deduplicated in order."""

    files: list[str] = field(default_factory=list)
    modules: list[str] = field(default_factory=list)
    funcs: list[str] = field(default_factory=list)

    def level(self, name: str) -> list[str]:
        return {"file": self.files, "module": self.modules, "func": self.funcs}[name]


def _strip_init(qualified: str) -> str:
    return qualified[: -len(".__init__")] if qualified.endswith(".__init__") else qualified


def _impl_type(qualified: str) -> str:
    """A Rust trait impl's method under its implementing type, as the golds write it:
    ``<Foo<T> as a::Trait<U>>.m`` -> ``Foo.m`` (code-intel's name says which trait; the gold's does not)."""
    if not qualified.startswith("<"):
        return qualified
    depths = accumulate((char == "<") - (char == ">") for char in qualified)
    end = next((i for i, depth in enumerate(depths) if depth == 0), len(qualified) - 1)  # the "<" that opens it closes
    implementor = qualified[1:end].split(" as ", 1)[0]
    return implementor.split("<", 1)[0].rsplit("::", 1)[-1] + qualified[end + 1 :]


def gold_from_edit_functions(edit_functions: Iterable[str], constructors_as_class: bool = True) -> Gold:
    """A task's gold, each list deduplicated in order; ``constructors_as_class``: ``Form.__init__`` is ``Form``."""
    gold = Gold()
    for entry in edit_functions:
        path, _, qualified = entry.partition(":")
        for items, item in (
            (gold.files, path),
            (gold.modules, f"{path}:{qualified.split('.')[0]}"),
            (gold.funcs, f"{path}:{_strip_init(qualified) if constructors_as_class else qualified}"),
        ):
            if item not in items:
                items.append(item)
    return gold


def split_id(node_id: str) -> tuple[str, str, str]:
    """``path:Qualified.name:Kind`` -> (path, qualified name, kind); a bare path gives ("path", "", "").

    The path ends at the first colon and the kind starts after the last: a qualified name may hold colons of its own
    (Rust's ``<Foo as fmt::Display>.fmt``), a repository path does not."""
    path, _, rest = node_id.partition(":")
    qualified, _, kind = rest.rpartition(":")
    return (path, qualified, kind) if qualified and kind else (node_id, "", "")


def fold(node_ids: Iterable[str], constructors_as_class: bool = True) -> dict[str, list[str]]:
    """Ranked node ids -> ranked files, modules and functions: first occurrence, deduplicated, named as the golds name
    them (``constructors_as_class``: ``Form.__init__`` is ``Form``, as in LocAgent's sets)."""
    out: dict[str, list[str]] = {level: [] for level in LEVELS}
    seen: dict[str, set[str]] = {level: set() for level in LEVELS}

    def add(level: str, item: str) -> None:
        if item not in seen[level]:
            seen[level].add(item)
            out[level].append(item)

    for node_id in node_ids:
        path, qualified, kind = split_id(node_id)
        if not path or path.startswith(("<external>", "community", "process")):
            continue
        add("file", path)
        if qualified and kind in _DEF_KINDS:
            name = _impl_type(qualified)
            name = _strip_init(name) if constructors_as_class else name
            add("module", f"{path}:{name.split('.')[0]}")
            add("func", f"{path}:{name}")
    return out


def gold_ranks(gold: Gold, ranked: dict[str, list[str]]) -> dict[str, list[int | None]]:
    """The 1-based rank of every gold item at each level (None when it is not in the list)."""
    out: dict[str, list[int | None]] = {}
    for level in LEVELS:
        position = {item: n for n, item in enumerate(ranked[level], 1)}
        out[level] = [position.get(item) for item in gold.level(level)]
    return out


def acc_at_k(ranks: Sequence[int | None], k: int) -> float | None:
    """1.0 when the top ``k`` hold min(|gold|, k) gold items, else 0.0; None for an empty gold (not counted)."""
    if not ranks:
        return None
    return float(sum(r is not None and r <= k for r in ranks) == min(len(ranks), k))


def reciprocal_rank(ranks: Sequence[int | None]) -> float | None:
    """1 / the rank of the first gold item found (0.0 when none is), None for an empty gold."""
    if not ranks:
        return None
    found = [r for r in ranks if r is not None]
    return 1.0 / min(found) if found else 0.0


def all_gold_at_k(ranks: Sequence[int | None], k: int) -> float | None:
    """1.0 only when EVERY gold item is in the top ``k`` (Acc@k caps the requirement at k items; this does not)."""
    if not ranks:
        return None
    return float(all(r is not None and r <= k for r in ranks))


def task_metrics(ranks: dict[str, list[int | None]]) -> dict[str, float | None]:
    """Every per-task metric this harness reports, keyed like ``file@5``, ``func_mrr``, ``func_all@10``."""
    out: dict[str, float | None] = {}
    for level in LEVELS:
        for k in K[level]:
            out[f"{level}@{k}"] = acc_at_k(ranks[level], k)
        out[f"{level}_mrr"] = reciprocal_rank(ranks[level])
    out["func_all@10"] = all_gold_at_k(ranks["func"], 10)
    return out


def mean(values: Iterable[float | None]) -> tuple[float, int, int]:
    """(mean, hits, n) over the values that are not None."""
    xs = [v for v in values if v is not None]
    return (sum(xs) / len(xs) if xs else 0.0, round(sum(xs)), len(xs))


def _resampled_mean_diffs(a: Sequence[float], b: Sequence[float], resamples: int, seed: int) -> tuple[float, list[float]]:
    """mean(a - b) and the sorted means of ``resamples`` paired resamples of the tasks."""
    if len(a) != len(b) or not a:
        raise ValueError("a paired test needs two equally long, non-empty lists")
    rng = random.Random(seed)
    diffs = [x - y for x, y in zip(a, b, strict=True)]
    m = len(diffs)
    return sum(diffs) / m, sorted(sum(diffs[rng.randrange(m)] for _ in range(m)) / m for _ in range(resamples))


def paired_bootstrap(a: Sequence[float], b: Sequence[float], resamples: int = 5000, seed: int = 7) -> tuple[float, float, float]:
    """mean(a - b) and its 95% percentile interval, resampling tasks (paired: one index draws both arms' values)."""
    diff, stats = _resampled_mean_diffs(a, b, resamples, seed)
    return diff, stats[int(0.025 * resamples)], stats[int(0.975 * resamples) - 1]


#: Below this many tasks that the two arms score differently, a bootstrap interval is too coarse to trust; the exact
#: sign test over those tasks decides instead.
MIN_DISCORDANT_FOR_BOOTSTRAP = 10


@dataclass(frozen=True)
class Paired:
    """One arm against another on the same tasks: the mean difference and its 95% bootstrap interval, the tasks each
    arm wins, and a two-sided p-value from the test the number of discordant tasks calls for."""

    diff: float
    lo: float
    hi: float
    won: int
    lost: int
    p: float
    method: str  # "bootstrap" or "sign"


def sign_test(won: int, lost: int) -> float:
    """Exact two-sided sign test: how likely a split at least this uneven is, if each discordant task were a coin."""
    n = won + lost
    if n == 0:
        return 1.0
    tail = sum(math.comb(n, i) for i in range(min(won, lost) + 1)) / 2**n
    return min(1.0, 2 * tail)


def paired_test(a: Sequence[float], b: Sequence[float], resamples: int = 5000, seed: int = 7) -> Paired:
    """``a`` against ``b``: the bootstrap's percentile p-value with ``MIN_DISCORDANT_FOR_BOOTSTRAP`` discordant tasks
    or more, the exact sign test below that. The interval is the bootstrap's either way."""
    diff, stats = _resampled_mean_diffs(a, b, resamples, seed)
    won = sum(x > y for x, y in zip(a, b, strict=True))
    lost = sum(x < y for x, y in zip(a, b, strict=True))
    lo, hi = stats[int(0.025 * resamples)], stats[int(0.975 * resamples) - 1]
    if won + lost < MIN_DISCORDANT_FOR_BOOTSTRAP:
        return Paired(diff, lo, hi, won, lost, sign_test(won, lost), "sign")
    # add-one: a finite resample never shows p = 0, only p below 1 / resamples
    below = (sum(s <= 0 for s in stats) + 1) / (resamples + 1)
    above = (sum(s >= 0 for s in stats) + 1) / (resamples + 1)
    return Paired(diff, lo, hi, won, lost, min(1.0, 2 * min(below, above)), "bootstrap")


def holm(pvalues: dict[str, float]) -> dict[str, float]:
    """Holm-adjusted p-values: the family of tests is judged together, so claiming any one of them stays at alpha."""
    adjusted: dict[str, float] = {}
    running = 0.0
    for rank, name in enumerate(sorted(pvalues, key=pvalues.__getitem__)):
        running = max(running, min(1.0, (len(pvalues) - rank) * pvalues[name]))
        adjusted[name] = running
    return adjusted


# -- gold from a patch ---------------------------------------------------------------------------------------------

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

#: (qualified name, first line, last line) of every definition in one file at the base commit
Definitions = Callable[[str], Sequence[tuple[str, int, int]]]


def _old_file_sections(patch: str) -> Iterator[tuple[str, list[str]]]:
    """(old path, its hunk lines) for each file of a unified diff that existed before it (new files are skipped)."""
    path: str | None = None
    body: list[str] = []
    for line in patch.splitlines():
        if line.startswith("--- "):
            if path is not None:
                yield path, body
            name = line[4:].split("\t")[0].strip()
            path, body = (None if name == "/dev/null" else name.removeprefix("a/")), []
        elif path is not None and not line.startswith(("+++ ", "diff ", "index ")):
            body.append(line)
    if path is not None:
        yield path, body


def _changes(body: list[str]) -> tuple[set[int], set[int]]:
    """(old lines deleted, old lines after which a pure insertion goes) for one file's hunk lines."""
    deleted: set[int] = set()
    inserted_after: set[int] = set()
    old = 0
    run: set[str] = set()  # the operations ("-", "+") since the last context line
    for line in [*body, " "]:  # a trailing context line closes the last run
        header = _HUNK.match(line)
        op = "@" if header else line[:1] or " "
        if op in " @":
            if run == {"+"}:
                inserted_after.add(old - 1)
            run = set()
            old = int(header.group(1)) if header else old + 1
        elif op in "+-":
            run.add(op)
            if op == "-":
                deleted.add(old)
                old += 1
    return deleted, inserted_after


def touched_lines(patch: str) -> dict[str, tuple[set[int], set[int]]]:
    """Per old path: (old lines the patch deletes, old lines after which a pure insertion goes).

    A run of changed lines that deletes anything is located by its deletions (its added lines replace them). Only a run
    of added lines alone is located by the old line before it."""
    return {path: _changes(body) for path, body in _old_file_sections(patch)}


def _innermost(defs: Sequence[tuple[str, int, int]], line: int, inserted: bool) -> str | None:
    """The smallest definition around ``line``; an insertion after ``line`` must also be before the definition's end."""
    around = [(end - start, name) for name, start, end in defs if start <= line < end or (not inserted and line == end)]
    return min(around)[1] if around else None


def gold_from_patch(patch: str, definitions: Definitions) -> Gold:
    """Existing definitions the patch changes: a deleted line inside one, or a line inserted between two of its lines.

    The innermost definition around a line wins (a method, not its class); lines outside every definition count for
    nothing. Python files only."""
    entries: list[str] = []
    for path, (deleted, inserted_after) in touched_lines(patch).items():
        if not path.endswith(".py"):
            continue
        defs = definitions(path)
        hits = [_innermost(defs, line, False) for line in sorted(deleted)]
        hits += [_innermost(defs, line, True) for line in sorted(inserted_after)]
        entries += [f"{path}:{name}" for name in hits if name is not None]
    return gold_from_edit_functions(entries)
