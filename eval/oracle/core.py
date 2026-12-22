"""Compiler-mutation oracle for impact depth 1 (language-free core).

For each target function or method, add a required keyword-only parameter with a unique sentinel name to its
signature in a scratch copy of the repository and run a type checker. Every call site that no longer type-checks
names that sentinel, so the checker's errors are the target's true callers (a lower bound: calls the checker
cannot see, such as dynamic dispatch, are missing). Each call line maps to the innermost enclosing symbol, the
same way the call tracer picks a caller (function or method, else the class body, else the file). The graph's
callers (CALLS in-edges, or the ``impact`` tool's depth-1 callers) are then scored against that truth.

The user's tree is never touched: every run works on a fresh copy of the tracked files, and every mutated file
is restored and verified by hash after each batch.
"""

from __future__ import annotations

import hashlib
import json
import math
import random
import re
import shutil
import subprocess
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

SENTINEL_PREFIX = "oracle_req_"
SENTINEL_RE = re.compile(rf"\b{SENTINEL_PREFIX}(\d+)\b")
TARGET_KINDS = ("Function", "Method")
SCOPE_KINDS = ("Function", "Method", "Class")
_TS_TEST = re.compile(r"\.(test|spec)(-d)?\.[cm]?[jt]sx?$")
# Decorators whose targets are not called with call syntax, so a mutation cannot observe their callers.
_UNOBSERVABLE_DECORATORS = re.compile(r"(^|\.)(property|cached_property|setter|getter|deleter|overload)\b")


# ---------------------------------------------------------------------------
# Data
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Symbol:
    id: str
    name: str
    kind: str
    file_path: str
    start_line: int
    end_line: int
    decorators: tuple[str, ...] = ()


@dataclass(frozen=True)
class Diagnostic:
    """One call site that no longer type-checks: repo-relative file, 1-based line, sentinel index."""

    file: str
    line: int
    sentinel: int


class Checker(Protocol):
    """A type checker that reports call sites missing a required sentinel parameter."""

    name: str
    version: str

    def available(self) -> bool: ...

    def mutate(self, source: str, symbol: Symbol, sentinel: str) -> str | None:
        """Return *source* with *sentinel* added as a required keyword-only parameter of *symbol*, or None."""
        ...

    def check(self, scratch: Path) -> list[Diagnostic]: ...


@dataclass
class GraphView:
    """What the oracle needs from a built graph: symbols with line ranges and CALLS in-edges."""

    symbols: dict[str, Symbol]
    file_nodes: dict[str, str]  # file_path -> File node id
    callers: dict[str, dict[str, str]]  # target id -> {caller id: resolution tier}

    @classmethod
    def from_graph(cls, graph: Any) -> GraphView:
        symbols: dict[str, Symbol] = {}
        file_nodes: dict[str, str] = {}
        for n in graph.iter_nodes():
            kind = str(getattr(n.kind, "value", n.kind))
            if kind == "File":
                file_nodes[n.file_path] = n.id
            elif kind in SCOPE_KINDS and n.start_line and n.end_line:
                symbols[n.id] = Symbol(n.id, n.name, kind, n.file_path, n.start_line, n.end_line, tuple(n.decorators or ()))
        callers: dict[str, dict[str, str]] = defaultdict(dict)
        for e in graph.iter_edges():
            if str(getattr(e.type, "value", e.type)) == "CALLS":
                callers[e.target_id][e.source_id] = str((e.metadata or {}).get("resolution_tier", "?"))
        for sources in callers.values():  # whoever constructs a class calls the constructor it runs
            for owner in [s for s, tier in sources.items() if tier == "constructor_init"]:
                del sources[owner]
                sources.update({s: tier for s, tier in callers.get(owner, {}).items() if tier != "constructor_init"})
        return cls(symbols, file_nodes, dict(callers))

    def enclosing(self, file_path: str, line: int) -> str:
        """The innermost function/method, else class, else the file containing *line*."""
        best: Symbol | None = None
        for s in self._by_file().get(file_path, ()):
            if s.start_line <= line <= s.end_line:
                rank = (s.kind != "Class", s.start_line)  # a def beats a class; then the innermost
                if best is None or rank >= (best.kind != "Class", best.start_line):
                    best = s
        if best is not None:
            return best.id
        return self.file_nodes.get(file_path, f"{file_path}:<module>")

    def _by_file(self) -> dict[str, list[Symbol]]:
        cache = self.__dict__.get("_by_file_cache")
        if cache is None:
            cache = defaultdict(list)
            for s in self.symbols.values():
                cache[s.file_path].append(s)
            self.__dict__["_by_file_cache"] = cache
        return cache


# ---------------------------------------------------------------------------
# Target selection (fixed, stratified, reproducible)
# ---------------------------------------------------------------------------


def is_test_path(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    return any(p in ("tests", "test", "testing") for p in parts[:-1]) or name.startswith("test_") or name.endswith("_test.py") or name == "conftest.py" or bool(_TS_TEST.search(name))


def candidate_targets(view: GraphView, include_tests: bool = False) -> list[Symbol]:
    out = []
    for s in view.symbols.values():
        if s.kind not in TARGET_KINDS or s.name.startswith("__"):
            continue
        if not include_tests and is_test_path(s.file_path):
            continue
        if any(_UNOBSERVABLE_DECORATORS.search(d) for d in s.decorators):
            continue
        out.append(s)
    return sorted(out, key=lambda s: s.id)


def select_targets(cands: list[Symbol], view: GraphView, n: int, seed: int) -> list[Symbol]:
    """Stratified sample: kind (function/method) x (graph has callers / none), proportional, at least 1 per stratum."""
    strata: dict[tuple[str, bool], list[Symbol]] = defaultdict(list)
    for s in cands:
        strata[(s.kind, bool(view.callers.get(s.id)))].append(s)
    n = min(n, len(cands))
    keys = sorted(strata)
    # Largest-remainder allocation: proportional, at least 1 per stratum (when n allows), capped by stratum size.
    share = {k: n * len(strata[k]) / len(cands) for k in keys} if cands else {}
    quota = {k: min(len(strata[k]), max(1 if n >= len(keys) else 0, int(share[k]))) for k in keys}
    while sum(quota.values()) < n:
        open_keys = [k for k in keys if quota[k] < len(strata[k])]
        quota[max(open_keys, key=lambda k: (share[k] - quota[k], k))] += 1
    while sum(quota.values()) > n:
        quota[max(keys, key=lambda k: (quota[k] - share[k], k))] -= 1
    rng = random.Random(seed)
    picked: list[Symbol] = []
    for k in keys:
        picked += rng.sample(strata[k], min(quota[k], len(strata[k])))
    return sorted(picked, key=lambda s: s.id)


def targets_hash(targets: Iterable[Symbol]) -> str:
    return hashlib.sha256("\n".join(sorted(t.id for t in targets)).encode()).hexdigest()[:16]


def save_targets(path: Path, targets: list[Symbol], meta: dict[str, Any]) -> None:
    path.write_text(json.dumps({**meta, "hash": targets_hash(targets), "targets": [asdict(t) for t in targets]}, indent=1) + "\n")


def load_targets(path: Path) -> list[Symbol]:
    data = json.loads(path.read_text())
    return [Symbol(**{**t, "decorators": tuple(t.get("decorators", ()))}) for t in data["targets"]]


# ---------------------------------------------------------------------------
# Scratch copy + mutation runs
# ---------------------------------------------------------------------------


def scratch_copy(repo: Path, dest: Path) -> Path:
    """Copy the git-tracked files of *repo* into *dest* (the user's tree is never modified)."""
    files = subprocess.run(["git", "-C", str(repo), "ls-files", "-z"], capture_output=True, check=True).stdout.split(b"\0")
    for raw in files:
        if not raw:
            continue
        rel = raw.decode()
        src = repo / rel
        if src.is_symlink() or not src.is_file():
            continue
        out = dest / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, out)
    return dest


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class Row:
    target: str
    truth: list[str]
    pred: dict[str, str]
    status: str = "ok"  # ok | not_mutated


@dataclass
class RunResult:
    rows: list[Row] = field(default_factory=list)
    checker_runs: int = 0


def run_oracle(
    scratch: Path,
    targets: list[Symbol],
    view: GraphView,
    checker: Checker,
    predicted: Callable[[list[str]], dict[str, dict[str, str]]],
    batch: int = 0,
    log: Callable[[str], None] = lambda _m: None,
) -> RunResult:
    """Mutate targets in batches (0 = all at once), run the checker, restore, and collect truth vs prediction.

    Batching is not free: when a call to one mutated target fails, the checker may type its result as Unknown and
    stop checking method calls on it, hiding another target's callers. Small batches (the CLI default is 10)
    matched one-at-a-time truth on the prototype's 109 targets; one batch of all of them lost 2 of 316 pairs.
    """
    pred_all = predicted([t.id for t in targets])
    result = RunResult()
    size = batch if batch > 0 else max(len(targets), 1)
    for start in range(0, len(targets), size):
        chunk = list(enumerate(targets[start : start + size], start=start))
        originals: dict[Path, bytes] = {}
        mutated: dict[int, Symbol] = {}
        for idx, sym in chunk:
            path = scratch / sym.file_path
            if not path.is_file():
                result.rows.append(Row(sym.id, [], pred_all.get(sym.id, {}), "not_mutated"))
                continue
            originals.setdefault(path, path.read_bytes())
            new = checker.mutate(path.read_text(), sym, f"{SENTINEL_PREFIX}{idx}")
            if new is None:
                result.rows.append(Row(sym.id, [], pred_all.get(sym.id, {}), "not_mutated"))
                continue
            path.write_text(new)
            mutated[idx] = sym
        try:
            diags = checker.check(scratch) if mutated else []
            result.checker_runs += bool(mutated)
        finally:
            for path, data in originals.items():
                path.write_bytes(data)
                if _sha(path.read_bytes()) != _sha(data):
                    raise RuntimeError(f"restore failed for {path}")
        truth: dict[int, set[str]] = defaultdict(set)
        for d in diags:
            if d.sentinel in mutated:
                truth[d.sentinel].add(view.enclosing(d.file, d.line))
        for idx, sym in mutated.items():
            result.rows.append(Row(sym.id, sorted(truth[idx]), pred_all.get(sym.id, {})))
        log(f"batch {start // size + 1}: {len(mutated)} mutated, {len(diags)} diagnostics")
    result.rows.sort(key=lambda r: r.target)
    return result


# ---------------------------------------------------------------------------
# Scoring
# ---------------------------------------------------------------------------


def wilson(k: int, n: int, z: float = 1.96) -> dict[str, Any]:
    """Point estimate with a Wilson 95 % interval."""
    if n == 0:
        return {"value": None, "lo": None, "hi": None, "num": k, "den": n}
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return {"value": round(p, 4), "lo": round(c - h, 4), "hi": round(c + h, 4), "num": k, "den": n}


def score(rows: list[Row]) -> dict[str, Any]:
    """Recall and precision over caller pairs; self-recursion is scored separately."""
    tp = t = p = p_obs = tp_obs = 0
    zero_den = zero_num = 0
    self_truth = self_pred = self_both = 0
    unconfirmed: list[str] = []
    tier_pred: dict[str, int] = defaultdict(int)
    tier_hit: dict[str, int] = defaultdict(int)
    ok = [r for r in rows if r.status == "ok"]
    for r in ok:
        truth = set(r.truth) - {r.target}
        pred = {c: tier for c, tier in r.pred.items() if c != r.target}
        self_truth += r.target in r.truth
        self_pred += r.target in r.pred
        self_both += r.target in r.truth and r.target in r.pred
        hit = truth & set(pred)
        tp += len(hit)
        t += len(truth)
        p += len(pred)
        for c, tier in pred.items():
            tier_pred[tier] += 1
            tier_hit[tier] += c in truth
        if truth:
            p_obs += len(pred)
            tp_obs += len(hit)
            zero_den += 1
            zero_num += not hit
        elif pred:
            unconfirmed.append(r.target)
    return {
        "targets_scored": len(ok),
        "targets_not_mutated": len(rows) - len(ok),
        "recall": wilson(tp, t),
        "precision": wilson(tp, p),
        "precision_observed": wilson(tp_obs, p_obs),
        "zero_caller_rate": wilson(zero_num, zero_den),
        "unconfirmed_targets": len(unconfirmed),
        "self_recursion": {"truth": self_truth, "pred": self_pred, "both": self_both},
        "per_tier": {k: {"pred": tier_pred[k], "confirmed": tier_hit[k]} for k in sorted(tier_pred)},
    }
