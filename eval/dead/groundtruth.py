"""Score dead-code tools on the skylos-groundtruth benchmark's Python rounds, with a scorer of our own.

The benchmark labels every function, method, class and imported name of a few drawn GitHub repositories (each at a
pinned commit) dead, alive, test_only or unsure before any tool runs on them, then publishes every tool's raw output
and its scores. This harness scores code-intel and the benchmark's competitors on the same labels.

- The benchmark is downloaded at run time: a tarball of its pinned commit (``fetch-bench``) under
  ``WORK/sota/gt-<sha>/``. Nothing from it is vendored here and none of its scripts is run. It has no licence file,
  so it is read as data only (manifests, packets, labels, published outputs and scores); its rules were
  reimplemented from its docs.
- ``validate`` proves the reimplementation: it rescores the benchmark's own published raw outputs
  (``results/run_results.json``) and must reproduce every count in its published ``results/deadcode-score.json``.
- ``fetch`` downloads every case at its pinned commit from codeload (no git clone), each into its own new empty
  directory, and records the tracked files in a git index kept OUTSIDE the tree (a ``.git`` file points at it):
  code-intel lists files with ``git ls-files``, and the benchmark scanned git clones. Nothing inside a downloaded
  repository is ever executed; symlinks are written as plain files holding the link target, as a clone with
  ``core.symlinks=false`` (the benchmark's) has them.
- ``run`` runs the arms and caches normalised findings ``{tool, round, repo, file, line, symbol, kind}`` in
  ``WORK/sota/runs/<round>/<tool>.jsonl``, each repository's status beside it in ``<tool>.runs.json``, raw outputs
  under ``raw/``; every run is logged with its time and versions in ``WORK/sota/runs/runs.log``.
- ``score``, ``compare`` and ``disagreements`` report on the cached runs.

Labels: a round's ``labeling/merged/final_labels.jsonl`` joined to ``labeling/packet.jsonl`` on ``item_id``.
``dead`` and ``alive`` are scored; ``test_only``, ``unsure`` and unresolved (null) labels are excluded and counted.

Matching (the benchmark's "Scoring" rule): a finding matches an item when the file is the same, the kind is in the
same group (import, or function/method/class), the last dotted part of the symbol is the same, and the line is
within 2 (10 for imports); failing that, it matches the only item of that group on exactly the same line. Each item
counts once per tool. Precision per group = matched items labeled dead / matched items labeled dead or alive;
recall = labeled-dead items matched / all labeled-dead items; both with 95 % Wilson intervals. Unmatched findings
and other kinds are counted, not scored. A crash or timeout finds nothing. Where the benchmark's scorer is more
specific than its prose, this follows the scorer, which produced the published numbers:

- precision counts matched ITEMS, not findings: two findings on one item count once, and a finding that matches an
  excluded (test_only / unsure / unresolved) item is neither scored nor counted as unmatched;
- among several same-name items within the tolerance the nearest line wins (a tie: the lower line);
- a finding's symbol is cut at its last ``.``, ``:`` or ``#`` and stripped of quotes, ``()*&`` and spaces; an empty
  symbol can match only by the same-line rule;
- the kinds ``type`` and ``export`` count as definitions; a finding whose path is absolute or has empty, ``.`` or
  ``..`` parts counts as another kind;
- a run whose status is not ``ok`` (error, timeout, missing) matches nothing but its repository's labeled items still
  count (intention to treat); only a run skipped for an unsupported language is left out.

Arms:
    skylos      the latest Skylos release on PyPI at install time, pinned (SKYLOS_VERSION): the platform wheel is
                downloaded, its sha256 checked against PyPI's and recorded, then installed with ``uv tool install``
                (uvx's tool store). Defaults, ``skylos <repo> --format json`` (confidence 60), as the benchmark runs it,
                with SKYLOS_JOBS=1 (its serial path: the sandbox denies the semaphore query a process pool needs).
    vulture-60  vulture 2.16 (the oracle venv): ``vulture <repo> --min-confidence 60``, as the benchmark runs it;
                an exit code other than 0 or 3 is a crash, as there.
    ruff        ruff 0.14.14: ``ruff check --select F401 --output-format json --isolated --no-cache <repo>``. The
                benchmark's ruff_dead also selects F841 (unused locals), which no group scores.
    code-intel  code-intel built from this working tree (tools.build_code_intel); its confirmed tier
                (``dead_status == "dead"``, ``dead_detail`` not "orphaned_chain": nothing refers to the symbol) on
                Function / Method / Class nodes. code-intel+unreachable reads the same graph and adds the dead symbols
                only dead code refers to (the unreachable tier, docs/decisions/0072-dead-code-tiers.md). Each is reported at its ``def`` /
                ``class`` line from the ast inventory (symbols.py), because code-intel's start line can be the first
                decorator's line. Unused imports come through the hook ``ci_import_findings``: the dead imports the
                build records. Before 2026-12-16 the two arms were named ci-lane and ci-lane+unreachable; runs
                cached under those names are still read.
Scanners run one at a time on an absolute repository path from an empty working directory, with tokens removed from
their environment and a 600 s timeout each.

Comparisons: F1 = 2tp / (2tp + fp + fn) from pooled counts (tp, fp: matched items labeled dead / alive; fn: dead items
no finding matched; 0 when the denominator is 0). ``compare`` gives a paired bootstrap of F1(a) - F1(b), 10000
resamples, seed 20261216, 95 % percentile interval (linear interpolation): by repository cluster (primary; each
resample draws the split's repositories with replacement and pools their counts) and by item (secondary).

Split: DEV = py-2026-12, py-2026-12-r2; HELD-OUT = py-2026-12-r3, py-2026-12-r4. code-intel runs on a HELD-OUT round only
with ``--allow-heldout`` (once per release candidate, never to tune a rule); ``disagreements`` refuses HELD-OUT rounds.

    cd code-intel
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth validate
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth fetch --round all
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth run --round dev --tools skylos,vulture-60,ruff,code-intel
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth score --split dev --published
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.groundtruth compare --split dev --a code-intel --b skylos
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import math
import os
import platform
import random
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from eval.dead.fixtures import ORACLE_PYTHON, WORK, git_env
from eval.dead.symbols import Index, inventory, tracked_py_files
from eval.dead.tools import WORKING_TREE, build_code_intel, extract_code_intel, tool_env, tree_digest

BENCH_SHA = "eb3f447427f4fd1ea0ce51613e940b5a07ce0101"
SOTA = WORK / "sota"
BENCH_DIR = SOTA / f"gt-{BENCH_SHA}"
REPOS = SOTA / "repos"
GITDIRS = SOTA / "gitdirs"
TARBALLS = SOTA / "tarballs"
RUNS = SOTA / "runs"
DBS = SOTA / "db"
WHEELS = SOTA / "wheels"
RUN_LOG = RUNS / "runs.log"

SPLITS: dict[str, tuple[str, ...]] = {"dev": ("py-2026-12", "py-2026-12-r2"), "heldout": ("py-2026-12-r3", "py-2026-12-r4")}
ROUND_SPLIT = {r: split for split, rounds in SPLITS.items() for r in rounds}

SKYLOS_VERSION = "5.12.2"  # the latest PyPI release on 2026-12-16, when this harness first ran
VULTURE_VERSION = "2.16"
RUFF_VERSION = "0.14.14"
TOOL_PYTHON = "3.12"
TIMEOUT = 600
SEED = 20261216
RESAMPLES = 10_000
Z95 = 1.959964

TOOLS = ("skylos", "vulture-60", "ruff", "code-intel", "code-intel+unreachable")
LEGACY_ARMS = {"code-intel": "ci-lane", "code-intel+unreachable": "ci-lane+unreachable"}  # names before 2026-12-16
COMPETITORS = ("skylos", "vulture-60", "ruff")
PUBLISHED_NAME = {"skylos": "skylos", "vulture-60": "vulture", "ruff": "ruff_dead"}
TOOL_GROUPS: dict[str, tuple[str, ...]] = {"ruff": ("import",)}  # an arm's output covers only these groups

# ----------------------------------------------------------------------------------------------- matching rule

GROUP_OF_KIND = {
    "import": "import",
    "function": "definition",
    "method": "definition",
    "class": "definition",
    "type": "definition",
    "export": "definition",
}
LINE_TOLERANCE = {"import": 10, "definition": 2}
GROUPS = ("definition", "import")
REPORT_GROUPS = ("definition", "import", "all")
SCORED_LABELS = ("dead", "alive")

# Kinds of the Python tools' rule ids (fixed codes), vulture's own words, and Skylos's catalog ids.
_RULE_KIND = {
    "F401": "import",
    "F841": "variable",
    "W0611": "import",
    "DC01": "variable",
    "DC02": "function",
    "DC03": "class",
    "DC04": "method",
    "DC05": "attribute",
    "DC06": "other",
    "DC07": "import",
    "DC08": "method",
    "dead:function": "function",
    "dead:class": "class",
    "dead:name": "other",
}
_VULTURE_WORD_KIND = {
    "function": "function",
    "method": "method",
    "class": "class",
    "import": "import",
    "variable": "variable",
    "attribute": "attribute",
    "property": "method",
    "argument": "parameter",
}
_SKYLOS_RULE_KIND = {
    "SKY-U001": "function",
    "SKY-U002": "import",
    "SKY-U003": "variable",
    "SKY-U004": "class",
    "SKY-U006": "parameter",
    "SKY-U007": "attribute",
    "SKY-U008": "export",
    "SKY-E004": "export",
}
_MESSAGE_KIND = re.compile(r"^unused[_ ](function|method|import|variable|class|parameter|file|attribute)(?:e?s)?\b", re.IGNORECASE)
_DRIVE = re.compile(r"^[A-Za-z]:")


def finding_kind(rule: str, message: str = "") -> str:
    """A finding's kind: its rule id first, then vulture's word, then a leading "unused <kind>" in the message."""
    rule = (rule or "").strip()
    if rule in _RULE_KIND:
        return _RULE_KIND[rule]
    head, sep, word = rule.partition(":")
    if sep and head.lower() == "vulture":
        return _VULTURE_WORD_KIND.get(word.strip().lower(), "other")
    m = _MESSAGE_KIND.match((message or "").strip())
    if m:
        return m.group(1).lower()
    return _SKYLOS_RULE_KIND.get(rule.upper(), "other")


def finding_symbol(raw: object, kind: str, file: str) -> str:
    """The part of a reported name that is compared: after the last ``.``, ``:`` or ``#``."""
    text = str(raw or "").strip().strip("`'\"")
    if kind == "file":
        return text.rsplit("/", 1)[-1] or PurePosixPath(file).name
    if not text:
        return ""
    return re.split(r"[.:#]", text)[-1].strip("()*& ")


def clean_path(raw: object) -> str | None:
    """A repo-relative POSIX path, or None for an absolute path or one with empty, ``.`` or ``..`` parts."""
    text = str(raw or "").replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or _DRIVE.match(text):
        return None
    if any(part in ("", ".", "..") for part in text.split("/")):
        return None
    return text


def _last_part(symbol: str) -> str:
    return symbol.rsplit(".", 1)[-1]


@dataclass(frozen=True)
class Item:
    item_id: str
    repo: str
    file: str
    line: int
    symbol: str
    kind: str
    label: str | None

    @property
    def group(self) -> str:
        return GROUP_OF_KIND[self.kind]

    @property
    def scored(self) -> bool:
        return self.label in SCORED_LABELS


@dataclass(frozen=True)
class Finding:
    tool: str
    round: str
    repo: str
    file: str | None
    line: int
    symbol: str
    kind: str

    @property
    def group(self) -> str | None:
        return GROUP_OF_KIND.get(self.kind)

    def row(self) -> dict[str, Any]:
        return {
            "tool": self.tool,
            "round": self.round,
            "repo": self.repo,
            "file": self.file,
            "line": self.line,
            "symbol": self.symbol,
            "kind": self.kind,
        }


class Matcher:
    """The labeled items of one repository, looked up by (file, group)."""

    def __init__(self, items: Iterable[Item]) -> None:
        self._pool: dict[tuple[str, str], list[Item]] = defaultdict(list)
        for it in items:
            self._pool[(it.file, it.group)].append(it)

    def match(self, file: str, group: str, line: int, symbol: str) -> Item | None:
        pool = self._pool.get((file, group), [])
        wanted = _last_part(symbol)
        if wanted:
            tol = LINE_TOLERANCE[group]
            near = [it for it in pool if _last_part(it.symbol) == wanted and abs(it.line - line) <= tol]
            if near:
                return min(near, key=lambda it: (abs(it.line - line), it.line))
        same_line = [it for it in pool if it.line == line]
        return same_line[0] if len(same_line) == 1 else None


# ----------------------------------------------------------------------------------------------- rounds


@dataclass(frozen=True)
class Case:
    repo: str
    sha: str
    case_id: str

    @property
    def dirname(self) -> str:
        return self.repo.replace("/", "__")


@dataclass
class Round:
    name: str
    cases: list[Case]
    items: list[Item]
    by_repo: dict[str, list[Item]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for it in self.items:
            self.by_repo.setdefault(it.repo, []).append(it)

    @property
    def split(self) -> str:
        return ROUND_SPLIT.get(self.name, "?")

    @property
    def dir(self) -> Path:
        return BENCH_DIR / "groundtruth" / self.name

    def items_of(self, repo: str) -> list[Item]:
        return self.by_repo.get(repo, [])

    def repo_dir(self, case: Case) -> Path:
        return REPOS / self.name / case.dirname


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write_json(path: Path, obj: Any) -> None:
    _write_text(path, json.dumps(obj, indent=1, sort_keys=True) + "\n")


def load_round(name: str, overlay: Path | None = None) -> Round:
    """A round's cases (run-manifest.json, cross-checked against manifest.json) and its labeled items.

    *overlay*, a directory of ``<round>.json`` files mapping item_id to ``{"label": ...}``, replaces those items'
    labels: a secondary label set (such as one corrected under the labeling rubric) scored beside the published one.
    The published labels themselves are never edited."""
    d = BENCH_DIR / "groundtruth" / name
    run_manifest = _read_json(d / "run-manifest.json")
    cases = [Case(c["repo"], c["commit_sha"], c["case_id"]) for c in run_manifest["repo_cases"]]
    drawn = {c["repo"].lower(): c["commit_sha"] for c in _read_json(d / "manifest.json")["cases"]}
    for c in cases:
        if drawn.get(c.repo.lower()) != c.sha:
            raise SystemExit(f"{name}: {c.repo} is pinned at {c.sha} in run-manifest.json but not in manifest.json")
    labels = {row["item_id"]: row.get("label") for row in _read_jsonl(d / "labeling" / "merged" / "final_labels.jsonl")}
    labels |= _overlay_labels(overlay, name)
    items = [
        Item(p["item_id"], p["repo"], p["file"], int(p["line"]), p["symbol"], p["kind"], labels.get(p["item_id"]))
        for p in _read_jsonl(d / "labeling" / "packet.jsonl")
    ]
    if len({it.item_id for it in items}) != len(items):
        raise SystemExit(f"{name}: duplicate item_id in the packet")
    return Round(name, cases, items)


def _overlay_labels(overlay: Path | None, name: str) -> dict[str, str]:
    """The overlay's labels for round *name*, with the file's sha256 on stderr so every log names the label set."""
    if overlay is None:
        return {}
    path = overlay / f"{name}.json"
    if not path.exists():
        raise SystemExit(f"label overlay {path} not found")
    data = path.read_bytes()
    print(f"labels: {name} overlaid by {path.name} sha256 {hashlib.sha256(data).hexdigest()}", file=sys.stderr)
    return {item_id: row["label"] for item_id, row in json.loads(data).items()}


def rounds_of(arg: str) -> list[str]:
    if arg == "all":
        return [*SPLITS["dev"], *SPLITS["heldout"]]
    if arg in SPLITS:
        return list(SPLITS[arg])
    if arg not in ROUND_SPLIT:
        raise SystemExit(f"unknown round {arg!r}: one of {', '.join(ROUND_SPLIT)}, dev, heldout, all")
    return [arg]


# ----------------------------------------------------------------------------------------------- scoring


@dataclass
class RepoRun:
    status: str  # ok | error | timeout | missing | skipped_unsupported_language
    findings: list[Finding] = field(default_factory=list)


@dataclass(frozen=True)
class Matched:
    status: str
    hits: frozenset[str]
    findings: int = 0
    other_kind: int = 0
    unmatched: int = 0


def match_run(run: RepoRun, matcher: Matcher) -> Matched:
    if run.status != "ok":
        return Matched(run.status, frozenset())
    hits: set[str] = set()
    other = unmatched = 0
    for f in run.findings:
        group = f.group
        if group is None or f.file is None:
            other += 1
            continue
        item = matcher.match(f.file, group, f.line, f.symbol)
        if item is None:
            unmatched += 1
        else:
            hits.add(item.item_id)
    return Matched("ok", frozenset(hits), len(run.findings), other, unmatched)


@dataclass
class Counts:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    alive: int = 0  # labeled alive

    @property
    def dead(self) -> int:
        return self.tp + self.fn

    def __add__(self, o: Counts) -> Counts:
        return Counts(self.tp + o.tp, self.fp + o.fp, self.fn + o.fn, self.alive + o.alive)

    @property
    def precision(self) -> float | None:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else None

    @property
    def recall(self) -> float | None:
        return self.tp / self.dead if self.dead else None

    @property
    def f1(self) -> float:
        return f1(self.tp, self.fp, self.fn)


def f1(tp: int, fp: int, fn: int) -> float:
    d = 2 * tp + fp + fn
    return 2 * tp / d if d else 0.0


def wilson(k: int, n: int, z: float = Z95) -> tuple[float, float]:
    if n <= 0:
        return 0.0, 0.0
    p = k / n
    z2 = z * z
    denom = 1 + z2 / n
    centre = (p + z2 / (2 * n)) / denom
    half = z * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n)) / denom
    return max(0.0, centre - half), min(1.0, centre + half)


def in_group(item: Item, group: str) -> bool:
    return group == "all" or item.group == group


@dataclass
class RoundScore:
    rnd: Round
    tools: list[str]
    repos: list[str]
    by_tool: dict[str, dict[str, Matched]]  # tool -> repo -> Matched; a skipped repository is absent

    def counts(self, tool: str, group: str, repo: str | None = None) -> Counts:
        c = Counts()
        for r in [repo] if repo is not None else self.repos:
            m = self.by_tool.get(tool, {}).get(r)
            if m is None:
                continue
            for it in self.rnd.items_of(r):
                if not it.scored or not in_group(it, group):
                    continue
                hit = it.item_id in m.hits
                if it.label == "dead":
                    c.tp += hit
                    c.fn += not hit
                else:
                    c.alive += 1
                    c.fp += hit
        return c

    def hit(self, tool: str, item: Item) -> bool:
        m = self.by_tool.get(tool, {}).get(item.repo)
        return m is not None and item.item_id in m.hits


def score_round(rnd: Round, runs: dict[str, dict[str, RepoRun]], repos: list[str] | None = None) -> RoundScore:
    repos = repos if repos is not None else [c.repo for c in rnd.cases]
    by_tool: dict[str, dict[str, Matched]] = {}
    for tool, per_repo in runs.items():
        out: dict[str, Matched] = {}
        for repo in repos:
            run = per_repo.get(repo) or RepoRun("missing")
            if run.status == "skipped_unsupported_language":
                continue
            out[repo] = match_run(run, Matcher(rnd.items_of(repo)))
        by_tool[tool] = out
    return RoundScore(rnd, list(runs), repos, by_tool)


def _rate(k: int, n: int) -> dict[str, Any]:
    return {"successes": k, "total": n, "rate": k / n if n else None, "ci95": list(wilson(k, n)) if n else None}


def _cell(c: Counts) -> dict[str, Any]:
    return {
        "precision": _rate(c.tp, c.tp + c.fp),
        "recall": _rate(c.tp, c.dead),
        "reported_dead": c.tp,
        "reported_alive": c.fp,
        "labeled_dead": c.dead,
        "labeled_alive": c.alive,
    }


def published_view(score: RoundScore) -> dict[str, Any]:
    """The score in the shape of the benchmark's deadcode-score.json (results, runs, excluded_labels)."""
    results: dict[str, Any] = {}
    for tool in score.tools:
        for group in GROUPS:
            scopes: dict[str, Any] = {}
            pooled = Counts()
            for repo in score.repos:
                if repo not in score.by_tool[tool]:
                    continue
                c = score.counts(tool, group, repo)
                if c.dead + c.alive:
                    scopes[repo] = _cell(c)
                    pooled = pooled + c
            if scopes:
                scopes["all"] = _cell(pooled)
                results.setdefault(tool, {})[group] = scopes
    runs: dict[str, list[dict[str, Any]]] = {}
    for tool in score.tools:
        rows = []
        for repo in score.repos:
            m = score.by_tool[tool].get(repo)
            if m is None:
                continue
            row: dict[str, Any] = {"repo": repo, "status": m.status, "findings": m.findings}
            if m.status == "ok":
                row.update(other_kind=m.other_kind, unmatched=m.unmatched)
            rows.append(row)
        if rows:
            runs[tool] = rows
    excluded: Counter[str] = Counter()
    for repo in score.repos:
        for it in score.rnd.items_of(repo):
            if not it.scored:
                excluded[f"{repo}:{it.label}"] += 1
    return {"tools": score.tools, "results": results, "runs": runs, "excluded_labels": dict(sorted(excluded.items()))}


def _diff(ours: Any, theirs: Any, path: str = "") -> list[str]:
    if isinstance(ours, dict) and isinstance(theirs, dict):
        out: list[str] = []
        for k in sorted(set(ours) | set(theirs), key=str):
            if k not in ours:
                out.append(f"{path}/{k}: only in the published score")
            elif k not in theirs:
                out.append(f"{path}/{k}: only in ours")
            else:
                out += _diff(ours[k], theirs[k], f"{path}/{k}")
        return out
    if isinstance(ours, list) and isinstance(theirs, list):
        if len(ours) != len(theirs):
            return [f"{path}: {len(ours)} entries, published {len(theirs)}"]
        return [d for i, (a, b) in enumerate(zip(ours, theirs)) for d in _diff(a, b, f"{path}[{i}]")]
    numbers = (int, float)
    if isinstance(ours, numbers) and isinstance(theirs, numbers) and not isinstance(ours, bool):
        return [] if abs(ours - theirs) <= 1e-9 else [f"{path}: ours {ours!r}, published {theirs!r}"]
    return [] if ours == theirs else [f"{path}: ours {ours!r}, published {theirs!r}"]


# ----------------------------------------------------------------------------------------------- validate


def published_runs(rnd: Round, run_results: dict[str, Any]) -> tuple[list[str], dict[str, dict[str, RepoRun]]]:
    """The benchmark's own raw tool outputs (run_results.json), as RepoRuns of normalised findings."""
    tools = list(run_results.get("dead_code_scanners") or [])
    runs: dict[str, dict[str, RepoRun]] = {t: {} for t in tools}
    repos = []
    for case in run_results.get("case_results") or []:
        repo = case["repo"]
        repos.append(repo)
        for tool in tools:
            raw = (case.get("dead_code_runs") or {}).get(tool) or {}
            status = raw.get("status") or "missing"
            findings = []
            for f in (raw.get("findings") or []) if status == "ok" else []:
                kind = finding_kind(f.get("rule_id", ""), f.get("message", ""))
                file = clean_path(f.get("file"))
                findings.append(
                    Finding(tool, rnd.name, repo, file, int(f.get("line") or 0), finding_symbol(f.get("symbol"), kind, file or ""), kind)
                )
            runs[tool][repo] = RepoRun(status, findings)
    return repos, runs


def published_run_file(rnd: Round) -> Path:
    """The run file behind the published score: a round that rescored a second Skylos build keeps it in
    run_results_scored.json (its score lists that build as one more tool)."""
    scored = rnd.dir / "results" / "run_results_scored.json"
    return scored if scored.exists() else rnd.dir / "results" / "run_results.json"


def validate(round_names: list[str]) -> int:
    failures = 0
    for name in round_names:
        rnd = load_round(name)
        run_file = published_run_file(rnd)
        published = _read_json(rnd.dir / "results" / "deadcode-score.json")
        run_results = _read_json(run_file)
        repos, runs = published_runs(rnd, run_results)
        score = score_round(rnd, runs, repos)
        ours = published_view(score)
        ours["scanner_versions"] = run_results.get("dead_code_scanner_versions") or {}
        diffs = _diff(ours, published)
        print(f"## {name} ({rnd.split}): {run_file.name} -> deadcode-score.json: {'OK' if not diffs else f'{len(diffs)} MISMATCHES'}")
        for tool in score.tools:
            bad = [d for d in diffs if d.startswith((f"/results/{tool}/", f"/runs/{tool}[", f"/runs/{tool}:"))]
            parts = []
            for group in GROUPS:
                c = sum((score.counts(tool, group, r) for r in repos), Counts())
                parts.append(f"{group} tp {c.tp} fp {c.fp} fn {c.fn}")
            runs_ok = sum(1 for m in score.by_tool[tool].values() if m.status == "ok")
            print(f"  {tool:13} {'ok' if not bad else 'MISMATCH'}  {'; '.join(parts)}  (runs ok {runs_ok}/{len(score.by_tool[tool])})")
        excluded = sum(ours["excluded_labels"].values())
        print(f"  excluded labels: {excluded} ({', '.join(sorted({k.rsplit(':', 1)[1] for k in ours['excluded_labels']})) or 'none'})")
        for d in diffs[:40]:
            print(f"  ! {d}")
        failures += len(diffs)
    print(f"validate: {'PASS' if not failures else f'FAIL ({failures} mismatches)'} on {len(round_names)} rounds")
    return 0 if not failures else 1


# ----------------------------------------------------------------------------------------------- downloads


def _download(url: str, timeout: int = 600, attempts: int = 4) -> bytes:
    """GET *url* with curl, retrying a failed or short transfer.

    curl, not urllib: through a filtering proxy urllib's reads of streamed codeload tarballs were cut short on most
    attempts, and ``read(n)`` returns a short body without an error when the server sent a Content-Length."""
    with tempfile.TemporaryDirectory(prefix="gt-dl-") as tmp:
        out = Path(tmp) / "body"
        for attempt in range(1, attempts + 1):
            cmd = [
                "curl",
                "-sS",
                "-f",
                "-L",
                "--max-time",
                str(timeout),
                "-A",
                "dead-code-eval",
                "-o",
                str(out),
                "-w",
                "%{size_download} %header{content-length}",
                url,
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True)
            size, _, expected = proc.stdout.strip().partition(" ")
            if proc.returncode == 0 and (not expected.strip() or expected.strip() == size):
                return out.read_bytes()
            if attempt == attempts:
                raise SystemExit(
                    f"download of {url} failed: curl exit {proc.returncode}, {size} of {expected or '?'} bytes, {proc.stderr.strip()[:200]}"
                )
            print(f"  download of {url} failed (curl exit {proc.returncode}); retry {attempt}/{attempts - 1}", file=sys.stderr)
            time.sleep(5 * attempt)
    raise AssertionError("unreachable")


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def extract_tarball(data: bytes, dest: Path) -> dict[str, Any]:
    """Unpack a codeload tarball (one top-level directory, stripped) into the new empty directory *dest*.

    Only directories and regular files are written; a symlink becomes a plain file holding its target (a git clone
    with core.symlinks=false), anything else is skipped. No path may leave *dest* or touch a ``.git``. A file the
    sandbox refuses to write (editor settings such as ``.vscode/settings.json``) is left out and listed in
    ``denied``."""
    if dest.exists() and any(dest.iterdir()):
        raise SystemExit(f"{dest} is not empty")
    dest.mkdir(parents=True, exist_ok=True)
    root = os.path.realpath(dest)
    stats: Counter[str] = Counter()
    denied: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tf:
        for m in tf:
            parts = m.name.split("/")[1:]
            if not parts or parts == [""]:
                continue
            if any(p in ("", ".", "..", ".git") for p in parts) or "\x00" in m.name:
                stats["skipped_bad_path"] += 1
                continue
            target = dest.joinpath(*parts)
            if not os.path.realpath(target).startswith(root + os.sep):
                stats["skipped_bad_path"] += 1
                continue
            try:
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif m.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    src = tf.extractfile(m)
                    target.write_bytes(src.read() if src else b"")
                    stats["files"] += 1
                elif m.issym():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_text(m.linkname, encoding="utf-8")
                    stats["symlinks_as_files"] += 1
                else:
                    stats["skipped_other"] += 1
            except PermissionError:
                denied.append("/".join(parts))
    return {**stats, "denied": denied}


def _git(args: list[str], cwd: Path | None = None) -> str:
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", "-c", "core.autocrlf=false", *args]
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=git_env(), check=True)
    return proc.stdout


def git_snapshot(repo_dir: Path, gitdir: Path, sha: str) -> None:
    """Record every file of *repo_dir* in a git repository kept at *gitdir*, outside the tree (``.git`` is a file
    pointing at it), so ``git ls-files`` lists what the pinned commit tracks."""
    if gitdir.exists():
        shutil.rmtree(gitdir)
    gitdir.parent.mkdir(parents=True, exist_ok=True)
    _git([f"--git-dir={gitdir}", f"--work-tree={repo_dir}", "init", "-q", "--template="])
    (repo_dir / ".git").write_text(f"gitdir: {gitdir}\n", encoding="utf-8")
    _git(["add", "-A", "-f"], cwd=repo_dir)
    _git(
        [
            "-c",
            "user.name=eval",
            "-c",
            "user.email=eval@localhost",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "maintenance.auto=false",
            "commit",
            "-q",
            "--no-verify",
            "-m",
            f"snapshot of {sha}",
        ],
        cwd=repo_dir,
    )


def fetch_round(rnd: Round, force: bool = False) -> None:
    state_file = REPOS / rnd.name / "fetch.json"
    state: dict[str, Any] = _read_json(state_file) if state_file.exists() else {}
    for case in rnd.cases:
        dest = rnd.repo_dir(case)
        prior = state.get(case.repo)
        if prior and prior.get("sha") == case.sha and (dest / ".git").is_file() and not force:
            print(f"  {rnd.name} {case.repo}: already fetched")
            continue
        if dest.exists():  # a fetch that died part-way (this harness's own directory), or --force
            print(f"  {rnd.name} {case.repo}: removing {'the old copy' if prior else 'an incomplete fetch'}")
            shutil.rmtree(dest)
        owner, name = case.repo.split("/", 1)
        url = f"https://codeload.github.com/{owner}/{name}/tar.gz/{case.sha}"
        t0 = time.monotonic()
        data = _download(url)
        tarball = TARBALLS / rnd.name / f"{case.dirname}-{case.sha}.tar.gz"
        tarball.parent.mkdir(parents=True, exist_ok=True)
        tmp = tarball.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, tarball)
        stats = extract_tarball(data, dest)
        git_snapshot(dest, GITDIRS / rnd.name / f"{case.dirname}.git", case.sha)
        attrs = [p for p in dest.rglob(".gitattributes") if "export-ignore" in p.read_text(encoding="utf-8", errors="replace")]
        state[case.repo] = {
            "sha": case.sha,
            "url": url,
            "tarball_sha256": _sha256(data),
            "bytes": len(data),
            "py_files": len(tracked_py_files(dest)),
            "export_ignore_in": [str(p.relative_to(dest)) for p in attrs],
            "fetched_utc": _now(),
            **stats,
        }
        _write_json(state_file, state)
        print(
            f"  {rnd.name} {case.repo}@{case.sha[:8]}: {len(data) // 1024} KiB, {stats.get('files', 0)} files"
            f" (not written: {stats['denied'] or 'none'}) in {time.monotonic() - t0:.1f}s"
        )


def fetch_bench(slug: str) -> None:
    """Download the benchmark at BENCH_SHA into BENCH_DIR (a new empty directory)."""
    owner, name = slug.split("/", 1)
    data = _download(f"https://codeload.github.com/{owner}/{name}/tar.gz/{BENCH_SHA}")
    stats = extract_tarball(data, BENCH_DIR)
    print(f"{BENCH_DIR}: {stats}, tarball sha256 {_sha256(data)}")


# ----------------------------------------------------------------------------------------------- tool installs


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _uv_env() -> dict[str, str]:
    tmp = Path(os.environ.get("TMPDIR") or tempfile.gettempdir())
    env = tool_env()
    env["UV_TOOL_DIR"] = str(tmp / "uv-tools")
    env["UV_TOOL_BIN_DIR"] = str(tmp / "uv-tools-bin")
    return env


def _tool_bin(name: str) -> Path:
    return Path(_uv_env()["UV_TOOL_BIN_DIR"]) / name


def _version_of(cmd: list[str]) -> str:
    proc = subprocess.run(cmd, capture_output=True, text=True, env=_uv_env(), timeout=120)
    return (proc.stdout or proc.stderr).strip().splitlines()[0] if (proc.stdout or proc.stderr).strip() else "unknown"


def _platform_wheel(files: list[dict[str, Any]]) -> dict[str, Any]:
    """The wheel uv would pick on this machine: the platform build, else the pure one."""
    machine = platform.machine().lower()
    arch = {"arm64": ("arm64", "aarch64"), "aarch64": ("arm64", "aarch64"), "x86_64": ("x86_64",), "amd64": ("x86_64", "amd64")}.get(
        machine, (machine,)
    )
    osname = {"darwin": "macosx", "linux": "manylinux", "win32": "win"}.get(sys.platform, sys.platform)
    wheels = [f for f in files if f["filename"].endswith(".whl")]
    for f in wheels:
        tag = f["filename"].rsplit("-", 1)[-1]
        if osname in tag and any(a in tag for a in arch):
            return f
    for f in wheels:
        if f["filename"].endswith("-none-any.whl"):
            return f
    raise SystemExit(f"no Skylos {SKYLOS_VERSION} wheel for {sys.platform}/{machine}")


def ensure_skylos() -> dict[str, Any]:
    """Skylos SKYLOS_VERSION: the platform wheel from PyPI, sha256-checked, installed with ``uv tool install``."""
    wheel_dir = WHEELS / f"skylos-{SKYLOS_VERSION}"
    meta_file = wheel_dir / "pypi.json"
    if not meta_file.exists():
        _write_text(meta_file, _download(f"https://pypi.org/pypi/skylos/{SKYLOS_VERSION}/json").decode())
    meta = _read_json(meta_file)
    pick = _platform_wheel(meta["urls"])
    wheel = wheel_dir / pick["filename"]
    if not wheel.exists():
        data = _download(pick["url"])
        tmp = wheel.with_suffix(".part")
        tmp.write_bytes(data)
        os.replace(tmp, wheel)
    sha = _sha256(wheel.read_bytes())
    if sha != pick["digests"]["sha256"]:
        raise SystemExit(f"{wheel.name}: sha256 {sha} is not PyPI's {pick['digests']['sha256']}")
    binary = _tool_bin("skylos")
    if not binary.exists() or SKYLOS_VERSION not in _version_of([str(binary), "--version"]):
        subprocess.run(["uv", "tool", "install", "--force", "--python", TOOL_PYTHON, str(wheel)], check=True, env=_uv_env())
    return {
        "version": _version_of([str(binary), "--version"]),
        "wheel": wheel.name,
        "wheel_sha256": sha,
        "uploaded": pick.get("upload_time_iso_8601"),
        "python": TOOL_PYTHON,
        "bin": str(binary),
        "env": SKYLOS_ENV,
    }


def ensure_ruff() -> dict[str, Any]:
    binary = _tool_bin("ruff")
    if not binary.exists() or RUFF_VERSION not in _version_of([str(binary), "--version"]):
        subprocess.run(["uv", "tool", "install", "--force", f"ruff=={RUFF_VERSION}"], check=True, env=_uv_env())
    return {"version": _version_of([str(binary), "--version"]), "bin": str(binary)}


def ensure_vulture() -> dict[str, Any]:
    version = _version_of([str(ORACLE_PYTHON), "-m", "vulture", "--version"])
    if VULTURE_VERSION not in version:
        raise SystemExit(f"the oracle venv has {version}, not vulture {VULTURE_VERSION}")
    py = _version_of([str(ORACLE_PYTHON), "--version"])
    return {"version": version, "python": py}


def ensure_code_intel() -> dict[str, Any]:
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=WORKING_TREE, capture_output=True, text=True, env=git_env()).stdout.strip()
    return {"version": f"code-intel {head[:10]}", "head": head, "tree_digest": tree_digest()}


# ----------------------------------------------------------------------------------------------- tool runs

_TOKENISH = ("TOKEN", "SECRET", "PASSWORD", "API_KEY", "APIKEY", "CREDENTIAL")
_TOKEN_PREFIXES = (
    "GITHUB_",
    "GH_",
    "ACTIONS_",
    "AWS_",
    "AZURE_",
    "GCP_",
    "GOOGLE_",
    "OPENAI_",
    "ANTHROPIC_",
    "PYPI_",
    "TWINE_",
    "NPM_",
    "SKYLOS_",
)


# Skylos parses files in a process pool, and Python's ProcessPoolExecutor first reads the POSIX semaphore limit
# (sysconf SC_SEM_NSEMS_MAX), which the sandbox this harness runs in denies: every scan died with "Operation not
# permitted". SKYLOS_JOBS=1 takes Skylos's own serial path over the same per-file analysis (the one it uses under its
# test suite); it changes how files are scheduled, not what is reported.
SKYLOS_ENV = {"SKYLOS_JOBS": "1"}


def scanner_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: v for k, v in tool_env().items() if not k.upper().startswith(_TOKEN_PREFIXES) and not any(t in k.upper() for t in _TOKENISH)}
    env.update(CI="true", NO_COLOR="1", TERM="dumb")
    env.update(extra or {})
    return env


@dataclass
class Proc:
    status: str  # ok | timeout | error
    returncode: int | None
    stdout: str
    stderr: str
    elapsed: float


def run_scanner(cmd: list[str], timeout: int = TIMEOUT, env: dict[str, str] | None = None) -> Proc:
    """Run *cmd* in its own session from an empty working directory; on a timeout its process group is killed."""
    with tempfile.TemporaryDirectory(prefix="gt-cwd-") as cwd:
        t0 = time.monotonic()
        try:
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                env=scanner_env(env),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                start_new_session=True,
            )
        except OSError as exc:
            return Proc("error", None, "", str(exc), 0.0)
        try:
            out, err = proc.communicate(timeout=timeout)
            status = "ok"
        except subprocess.TimeoutExpired:
            _kill_group(proc.pid)
            out, err = proc.communicate()
            status = "timeout"
        _kill_group(proc.pid)  # workers the scanner left behind
        return Proc(status, proc.returncode, out or "", err or "", round(time.monotonic() - t0, 3))


def _kill_group(pid: int) -> None:
    try:
        os.killpg(pid, signal.SIGKILL)  # the session this harness started for the scanner (its pgid is its pid)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def parse_json_output(text: str) -> Any | None:
    """A JSON document on stdout, tolerating text before or after it."""
    text = text.strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        pass
    spans = sorted((text.find(o), text.rfind(c)) for o, c in (("{", "}"), ("[", "]")) if text.find(o) != -1)
    for start, end in spans:
        if end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    return None


def repo_relative(raw: str, root: Path) -> str:
    """A tool's reported path made relative to the scanned repository (absolute paths inside it are cut)."""
    if not raw:
        return ""
    p = Path(raw)
    if p.is_absolute():
        try:
            return p.resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            pass
    text = raw.replace("\\", "/")
    while text.startswith(("./", "/")):
        text = text[1:] if text.startswith("/") else text[2:]
    return text


def _finding(tool: str, rnd: Round, case: Case, file: str, line: object, symbol: object, kind: str) -> Finding:
    path = clean_path(file)
    return Finding(
        tool, rnd.name, case.repo, path, int(str(line or 0).split("-", 1)[0] or 0), finding_symbol(symbol, kind, path or ""), kind
    )


# Skylos's dead-code lists and the rule each implies when an entry names none (the lists the benchmark reads).
SKYLOS_LISTS = (
    ("unused_functions", "SKY-U001"),
    ("unused_imports", "SKY-U002"),
    ("unused_classes", "SKY-U004"),
    ("unused_variables", "SKY-U003"),
    ("unused_parameters", "SKY-U006"),
    ("unused_files", "skylos:unused_file"),
    ("unused_exports", "SKY-E004"),
)


def skylos_findings(payload: dict[str, Any], rnd: Round, case: Case, root: Path) -> list[Finding]:
    out = []
    for key, default_rule in SKYLOS_LISTS:
        entries = payload.get(key) or []
        for e in entries if isinstance(entries, list) else []:
            if not isinstance(e, dict):
                continue
            file = repo_relative(str(e.get("file") or ""), root)
            if not file:
                continue
            symbol = str(e.get("simple_name") or e.get("name") or PurePosixPath(file).name).strip()
            rule = str(e.get("rule_id") or default_rule).strip()
            message = str(e.get("message") or f"{key}: {symbol}").strip()
            out.append(_finding("skylos", rnd, case, file, e.get("line"), symbol, finding_kind(rule, message)))
    return out


_VULTURE_LINE = re.compile(r"^(?P<file>.+?):(?P<line>\d+): unused (?P<what>[a-z_ ]+?) '(?P<name>[^']+)'")


def vulture_findings(text: str, rnd: Round, case: Case, root: Path) -> list[Finding]:
    out = []
    for line in text.splitlines():
        m = _VULTURE_LINE.match(line.strip())
        if not m:
            continue
        file = repo_relative(m["file"], root)
        if file:
            kind = finding_kind("vulture:" + m["what"].strip().replace(" ", "_"))
            out.append(_finding("vulture-60", rnd, case, file, m["line"], m["name"], kind))
    return out


_BACKTICKED = re.compile(r"`([^`]+)`")


def ruff_findings(payload: Any, rnd: Round, case: Case, root: Path) -> list[Finding]:
    out = []
    for e in payload if isinstance(payload, list) else []:
        if not isinstance(e, dict) or not e.get("code"):
            continue
        file = repo_relative(str(e.get("filename") or ""), root)
        if not file:
            continue
        m = _BACKTICKED.search(str(e.get("message") or ""))
        symbol = m.group(1).split(".")[-1].strip() if m else ""
        out.append(_finding("ruff", rnd, case, file, (e.get("location") or {}).get("row"), symbol, finding_kind(str(e["code"]))))
    return out


@dataclass
class ToolRun:
    run: RepoRun
    info: dict[str, Any]


def _raw_path(rnd: Round, tool: str, case: Case, ext: str) -> Path:
    p = RUNS / rnd.name / "raw" / tool / f"{case.dirname}.{ext}"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _scanner_run(
    tool: str,
    cmd: list[str],
    rnd: Round,
    case: Case,
    root: Path,
    ext: str,
    ok_codes: tuple[int, ...] | None,
    parse: Callable[[str], list[Finding] | None],
    env: dict[str, str] | None = None,
) -> ToolRun:
    p = run_scanner(cmd, env=env)
    raw = _raw_path(rnd, tool, case, ext)
    _write_text(raw, p.stdout)
    info: dict[str, Any] = {
        "elapsed": p.elapsed,
        "exit_code": p.returncode,
        "raw": str(raw.relative_to(SOTA)),
        "stderr_tail": p.stderr[-500:],
    }
    if p.status != "ok":
        return ToolRun(
            RepoRun(p.status),
            {**info, "status": p.status, "error": f"timeout after {TIMEOUT}s" if p.status == "timeout" else p.stderr[-500:]},
        )
    if ok_codes is not None and p.returncode not in ok_codes:
        return ToolRun(RepoRun("error"), {**info, "status": "error", "error": f"exit {p.returncode}"})
    findings = parse(p.stdout)
    if findings is None:
        return ToolRun(RepoRun("error"), {**info, "status": "error", "error": "no JSON on stdout"})
    return ToolRun(RepoRun("ok", findings), {**info, "status": "ok", "findings": len(findings)})


def run_skylos(rnd: Round, case: Case, root: Path, meta: dict[str, Any]) -> ToolRun:
    unread: dict[str, int] = {}

    def parse(out: str) -> list[Finding] | None:
        payload = parse_json_output(out)
        if not isinstance(payload, dict):
            return None
        known = {k for k, _ in SKYLOS_LISTS}  # lists neither this harness nor the benchmark reads, made visible
        unread.update({k: len(v) for k, v in payload.items() if k.startswith("unused_") and k not in known and isinstance(v, list)})
        return skylos_findings(payload, rnd, case, root)

    tr = _scanner_run("skylos", [meta["bin"], str(root), "--format", "json"], rnd, case, root, "json", None, parse, meta["env"])
    tr.info["unread_lists"] = unread
    return tr


def run_vulture(rnd: Round, case: Case, root: Path, meta: dict[str, Any]) -> ToolRun:
    cmd = [str(ORACLE_PYTHON), "-m", "vulture", str(root), "--min-confidence", "60"]
    return _scanner_run("vulture-60", cmd, rnd, case, root, "txt", (0, 3), lambda out: vulture_findings(out, rnd, case, root))


def run_ruff(rnd: Round, case: Case, root: Path, meta: dict[str, Any]) -> ToolRun:
    def parse(out: str) -> list[Finding] | None:
        payload = parse_json_output(out)
        return ruff_findings(payload, rnd, case, root) if isinstance(payload, list) else None

    cmd = [meta["bin"], "check", "--select", "F401", "--output-format", "json", "--isolated", "--no-cache", str(root)]
    return _scanner_run("ruff", cmd, rnd, case, root, "json", None, parse)


CI_DEFINITION_KINDS = {"Function": "function", "Method": "method", "Class": "class"}


def ci_definition_line(row: dict[str, Any], index: Index) -> int | None:
    """The ``def`` / ``class`` line of a code-intel node (its start line can be its first decorator's)."""
    sym = index.get(row["file"], row["qualname"]) or index.at(row["file"], row["start"] or 0, row["name"])
    return sym.line if sym is not None else None


def ci_import_findings(rows: list[dict[str, Any]], rnd: Round, case: Case, tool: str = "code-intel") -> list[Finding]:
    """code-intel's unused imports, from the graph rows _ci_extract.py prints: the hook for import output.

    a code-intel build without unused-import output returns nothing here. A graph that records
    them (the File node's ``dead_imports``) comes out of the extractor as rows of kind "Import": name = the imported
    symbol, qualname = the name it binds, start = its line. The benchmark names an import by what it binds when it
    is aliased (``import numpy as np``: ``np``) and by its dotted name otherwise (``import os.path``), and the
    scorer compares last dotted parts, so the bound name is used only for an aliased import."""
    out = []
    for r in rows:
        if r.get("kind") != "Import" or r.get("status") != "dead":
            continue
        name, bound = str(r.get("name") or ""), str(r.get("qualname") or "")
        aliased = bool(bound) and bound not in (name.split(".")[0], name.split(".")[-1])
        out.append(_finding(tool, rnd, case, r["file"], r.get("start") or 0, bound if aliased else name, "import"))
    return out


def run_code_intel(rnd: Round, case: Case, root: Path, meta: dict[str, Any]) -> ToolRun:
    db = DBS / rnd.name / f"{case.dirname}.code-intel" / "graph.db"
    log = _raw_path(rnd, "code-intel", case, "build.log")
    t0 = time.monotonic()
    try:
        build_code_intel("code-intel", root, db, log, timeout=TIMEOUT)
        rows = extract_code_intel("code-intel", db)
    except subprocess.TimeoutExpired:
        return ToolRun(
            RepoRun("timeout"), {"status": "timeout", "elapsed": round(time.monotonic() - t0, 3), "error": f"timeout after {TIMEOUT}s"}
        )
    except (RuntimeError, subprocess.CalledProcessError) as exc:
        return ToolRun(RepoRun("error"), {"status": "error", "elapsed": round(time.monotonic() - t0, 3), "error": str(exc)[-500:]})
    elapsed = round(time.monotonic() - t0, 3)
    raw = _raw_path(rnd, "code-intel", case, "jsonl")
    _write_text(raw, "".join(json.dumps(r) + "\n" for r in rows))
    return _ci_run("code-intel", rows, rnd, case, root, {"elapsed": elapsed, "raw": str(raw.relative_to(SOTA))})


def run_code_intel_unreachable(rnd: Round, case: Case, root: Path, meta: dict[str, Any]) -> ToolRun:
    """The code-intel+unreachable arm: the graph the code-intel arm just built, read with its unreachable tier too."""
    raw = _raw_path(rnd, _stored_name(rnd, "code-intel"), case, "jsonl")
    if not raw.exists():
        return ToolRun(RepoRun("missing"), {"status": "missing", "error": "run the code-intel arm first"})
    return _ci_run("code-intel+unreachable", _read_jsonl(raw), rnd, case, root, {"elapsed": 0, "raw": str(raw.relative_to(SOTA))})


def _ci_run(tool: str, rows: list[dict[str, Any]], rnd: Round, case: Case, root: Path, info: dict[str, Any]) -> ToolRun:
    """Findings from code-intel's rows. code-intel reports its confirmed tier (dead, and nothing refers to it);
    code-intel+unreachable adds the dead symbols only dead code refers to (dead_detail "orphaned_chain")."""
    with_unreachable = tool == "code-intel+unreachable"
    index = Index(inventory(root, tracked_py_files(root)))
    findings, unplaced = [], 0
    for r in rows:
        kind = CI_DEFINITION_KINDS.get(r["kind"])
        if r.get("status") != "dead" or kind is None or (r.get("detail") == "orphaned_chain" and not with_unreachable):
            continue
        line = ci_definition_line(r, index)
        if line is None:
            unplaced += 1
            line = r["start"] or 0
        findings.append(_finding(tool, rnd, case, r["file"], line, r["name"], kind))
    imports = ci_import_findings(rows, rnd, case, tool)
    findings += imports
    info |= {"status": "ok", "findings": len(findings), "import_findings": len(imports), "unplaced": unplaced, "nodes": len(rows)}
    return ToolRun(RepoRun("ok", findings), info)


RUNNERS: dict[str, tuple[Callable[[], dict[str, Any]], Callable[[Round, Case, Path, dict[str, Any]], ToolRun]]] = {
    "skylos": (ensure_skylos, run_skylos),
    "vulture-60": (ensure_vulture, run_vulture),
    "ruff": (ensure_ruff, run_ruff),
    "code-intel": (ensure_code_intel, run_code_intel),
    "code-intel+unreachable": (ensure_code_intel, run_code_intel_unreachable),
}


def _dirty(root: Path) -> int:
    """Files a tool left in the tree (untracked or changed), from the snapshot's git index."""
    try:
        return len([ln for ln in _git(["status", "--porcelain", "--untracked-files=all"], cwd=root).splitlines() if ln.strip()])
    except subprocess.CalledProcessError:
        return -1


def run_round(rnd: Round, tools: list[str], allow_heldout: bool = False) -> None:
    if any(t.startswith("code-intel") for t in tools) and rnd.split != "dev" and not allow_heldout:
        raise SystemExit(f"{rnd.name} is HELD-OUT: code-intel runs there only with --allow-heldout (once per release candidate)")
    for tool in tools:
        ensure, runner = RUNNERS[tool]
        meta = ensure()
        started = _now()
        rows: list[dict[str, Any]] = []
        repos: dict[str, Any] = {}
        for case in rnd.cases:
            root = rnd.repo_dir(case)
            if not (root / ".git").is_file():
                raise SystemExit(f"{rnd.name} {case.repo} is not fetched: run `fetch --round {rnd.name}` first")
            before = _dirty(root)
            tr = runner(rnd, case, root, meta)
            tr.info["left_in_tree"] = _dirty(root) - before
            repos[case.repo] = tr.info
            rows += [f.row() for f in tr.run.findings]
            print(
                f"  {rnd.name} {tool} {case.repo}: {tr.info['status']} {tr.info.get('findings', 0)} findings in {tr.info.get('elapsed', 0)}s"
            )
        out = RUNS / rnd.name
        _write_text(out / f"{tool}.jsonl", "".join(json.dumps(r, sort_keys=True) + "\n" for r in rows))
        record = {
            "tool": tool,
            "round": rnd.name,
            "started": started,
            "finished": _now(),
            "meta": {k: v for k, v in meta.items() if k != "bin"},
            "repos": repos,
        }
        _write_json(out / f"{tool}.runs.json", record)
        statuses = Counter(r["status"] for r in repos.values())
        extra = {k: v for k, v in meta.items() if k in ("wheel", "wheel_sha256", "python", "env", "tree_digest", "lane_digest", "head")}
        elapsed = round(sum(float(r.get("elapsed") or 0) for r in repos.values()), 1)
        RUN_LOG.parent.mkdir(parents=True, exist_ok=True)
        with RUN_LOG.open("a", encoding="utf-8") as fh:
            fh.write(
                f"{record['finished']} round={rnd.name} split={rnd.split} tool={tool} version={meta['version']!r} {json.dumps(extra, sort_keys=True)} statuses={dict(statuses)} findings={len(rows)} elapsed={elapsed}s\n"
            )


def _stored_name(rnd: Round, tool: str) -> str:
    """The name *tool*'s run of *rnd* is cached under: its own, or the name it had before 2026-12-16."""
    old = LEGACY_ARMS.get(tool)
    if old and not (RUNS / rnd.name / f"{tool}.runs.json").exists() and (RUNS / rnd.name / f"{old}.runs.json").exists():
        return old
    return tool


def load_runs(rnd: Round, tool: str) -> dict[str, RepoRun] | None:
    """Our cached run of *tool* on *rnd* (None if it never ran). A stale code-intel run is flagged on stderr."""
    out, stored = RUNS / rnd.name, _stored_name(rnd, tool)
    if not (out / f"{stored}.runs.json").exists():
        return None
    record = _read_json(out / f"{stored}.runs.json")
    ran_at = record["meta"].get("tree_digest", record["meta"].get("lane_digest"))
    if tool in LEGACY_ARMS and ran_at != tree_digest():
        print(f"warning: {rnd.name} {tool} ran at tree digest {ran_at}, the tree is now {tree_digest()}", file=sys.stderr)
    findings: dict[str, list[Finding]] = defaultdict(list)
    for r in _read_jsonl(out / f"{stored}.jsonl"):
        findings[r["repo"]].append(Finding(tool, r["round"], r["repo"], r["file"], int(r["line"]), r["symbol"], r["kind"]))
    return {repo: RepoRun(info["status"], findings.get(repo, [])) for repo, info in record["repos"].items()}


def run_versions(rnd: Round, tool: str) -> str:
    f = RUNS / rnd.name / f"{_stored_name(rnd, tool)}.runs.json"
    return _read_json(f)["meta"].get("version", "?") if f.exists() else "?"


# ----------------------------------------------------------------------------------------------- reports


def _fmt_rate(k: int, n: int) -> str:
    if not n:
        return "n/a"
    lo, hi = wilson(k, n)
    return f"{k / n:.2f} ({k}/{n}, {lo:.2f}-{hi:.2f})"


def _row(name: str, group: str, c: Counts) -> str:
    return f"| {name} | {group} | {c.tp} | {c.fp} | {c.fn} | {_fmt_rate(c.tp, c.tp + c.fp)} | {_fmt_rate(c.tp, c.dead)} | {c.f1:.3f} |"


_HEADER = ["| arm | group | tp | fp | fn | precision (95% CI) | recall (95% CI) | F1 |", "|---|---|---|---|---|---|---|---|"]


def published_counts(rnd: Round, tool: str, group: str) -> Counts | None:
    """Pooled counts from the benchmark's published score ("all" scope)."""
    score = _read_json(rnd.dir / "results" / "deadcode-score.json")
    cells = score["results"].get(tool, {})
    groups = GROUPS if group == "all" else (group,)
    c = Counts()
    found = False
    for g in groups:
        cell = cells.get(g, {}).get("all")
        if cell:
            found = True
            c = c + Counts(
                cell["reported_dead"], cell["reported_alive"], cell["labeled_dead"] - cell["reported_dead"], cell["labeled_alive"]
            )
    return c if found else None


def scored(rounds: list[Round], tools: list[str]) -> tuple[list[RoundScore], list[str]]:
    """Each round scored on the tools that have a cached run on every one of *rounds*."""
    loaded = {(r.name, t): load_runs(r, t) for r in rounds for t in tools}
    present = []
    for tool in tools:
        missing = [r.name for r in rounds if loaded[(r.name, tool)] is None]
        if missing:
            print(f"(no cached {tool} run on {', '.join(missing)}; left out)", file=sys.stderr)
        else:
            present.append(tool)
    scores = [score_round(rnd, {t: loaded[(rnd.name, t)] or {} for t in present}) for rnd in rounds]
    return scores, present


def score_report(rounds: list[Round], tools: list[str], published: bool, per_round: bool) -> str:
    lines: list[str] = []
    blocks = [[r] for r in rounds] if per_round else [rounds]
    for block in blocks:
        scores, present = scored(block, tools)
        names = ", ".join(r.name for r in block)
        lines += [f"### {names} ({', '.join(sorted({r.split for r in block}))})", "", *_HEADER]
        for group in REPORT_GROUPS:
            for tool in present:
                if group not in TOOL_GROUPS.get(tool, (*GROUPS, "all")):
                    continue
                c = sum((s.counts(tool, group) for s in scores), Counts())
                versions = sorted({run_versions(r, tool) for r in block})
                lines.append(_row(f"{tool} ({'; '.join(versions)})", group, c))
                pub = PUBLISHED_NAME.get(tool)
                if published and pub:
                    pcs = [published_counts(r, pub, group) for r in block]
                    if all(p is not None for p in pcs):
                        pc = sum((p for p in pcs if p is not None), Counts())
                        pv = sorted(
                            {_read_json(r.dir / "results" / "deadcode-score.json")["scanner_versions"].get(pub, "?") for r in block}
                        )
                        lines.append(_row(f"published {pub} ({'; '.join(pv)})", group, pc))
        runs_line = []
        for tool in present:
            st = Counter(m.status for s in scores for m in s.by_tool[tool].values())
            f = sum(m.findings for s in scores for m in s.by_tool[tool].values())
            other = sum(m.other_kind for s in scores for m in s.by_tool[tool].values())
            unm = sum(m.unmatched for s in scores for m in s.by_tool[tool].values())
            runs_line.append(f"{tool}: runs {dict(st)}, findings {f}, other kinds {other}, unmatched {unm}")
        excluded = Counter(str(it.label) for r in block for it in r.items if not it.scored)
        lines += ["", "Runs: " + "; ".join(runs_line) + ".", f"Excluded labels: {dict(excluded) or 'none'}.", ""]
    return "\n".join(lines)


def percentile(sorted_values: list[float], q: float) -> float:
    pos = q * (len(sorted_values) - 1)
    lo = math.floor(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def _f1_diff(ca: Counts, cb: Counts) -> float:
    return ca.f1 - cb.f1


def bootstrap_repos(units: list[tuple[Counts, Counts]], resamples: int = RESAMPLES, seed: int = SEED) -> list[float]:
    """F1(a) - F1(b) over resamples of the repositories (with replacement), counts pooled over the drawn ones."""
    rng = random.Random(seed)
    out = []
    for _ in range(resamples):
        ca, cb = Counts(), Counts()
        for a, b in rng.choices(units, k=len(units)):
            ca, cb = ca + a, cb + b
        out.append(_f1_diff(ca, cb))
    return sorted(out)


def bootstrap_items(cells: list[tuple[str, bool, bool]], resamples: int = RESAMPLES, seed: int = SEED) -> list[float]:
    """F1(a) - F1(b) over resamples of the labeled items (with replacement); a cell is (label, a hit, b hit)."""
    rng = random.Random(seed)
    kinds = sorted(set(cells))
    code = {k: i for i, k in enumerate(kinds)}
    population = [code[c] for c in cells]

    def counts(tally: Counter[int], side: int) -> Counts:
        c = Counts()
        for i, n in tally.items():
            label, *hits = kinds[i]
            hit = hits[side]
            if label == "dead":
                c.tp += n * hit
                c.fn += n * (not hit)
            else:
                c.alive += n
                c.fp += n * hit
        return c

    out = []
    for _ in range(resamples):
        tally = Counter(rng.choices(population, k=len(population)))
        out.append(_f1_diff(counts(tally, 0), counts(tally, 1)))
    return sorted(out)


def compare(rounds: list[Round], a: str, b: str, groups: tuple[str, ...] = REPORT_GROUPS) -> str:
    scores, present = scored(rounds, [a, b])
    if present != [a, b]:
        raise SystemExit(f"need cached runs of both {a} and {b} on {', '.join(r.name for r in rounds)}")
    lines = [
        f"### F1({a}) - F1({b}) on {', '.join(r.name for r in rounds)}: paired bootstrap, {RESAMPLES} resamples, seed {SEED}, 95% percentile interval",
        "",
        f"| group | F1 {a} | F1 {b} | diff | repo-cluster CI (primary) | item-level CI | repos | items |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for group in groups:
        units = [(s.counts(a, group, repo), s.counts(b, group, repo)) for s in scores for repo in s.repos]
        cells = [
            (it.label or "", s.hit(a, it), s.hit(b, it))
            for s in scores
            for it in s.rnd.items
            if it.scored and in_group(it, group) and it.repo in s.repos
        ]
        ca = sum((u[0] for u in units), Counts())
        cb = sum((u[1] for u in units), Counts())
        rep = bootstrap_repos(units)
        itm = bootstrap_items(cells)
        lo_r, hi_r = percentile(rep, 0.025), percentile(rep, 0.975)
        lo_i, hi_i = percentile(itm, 0.025), percentile(itm, 0.975)
        verdict = " (lower bound > 0)" if lo_r > 0 else ""
        lines.append(
            f"| {group} | {ca.f1:.3f} | {cb.f1:.3f} | {ca.f1 - cb.f1:+.3f} | [{lo_r:+.3f}, {hi_r:+.3f}]{verdict} | [{lo_i:+.3f}, {hi_i:+.3f}] | {len(units)} | {len(cells)} |"
        )
    return "\n".join(lines) + "\n"


def _ci_rows(rnd: Round, case: Case) -> list[dict[str, Any]]:
    raw = RUNS / rnd.name / "raw" / _stored_name(rnd, "code-intel") / f"{case.dirname}.jsonl"
    if not raw.exists():
        return []
    index = Index(inventory(rnd.repo_dir(case), tracked_py_files(rnd.repo_dir(case))))
    rows = []
    for r in _read_jsonl(raw):
        if r["kind"] in CI_DEFINITION_KINDS:
            rows.append({**r, "def_line": ci_definition_line(r, index) or r["start"] or 0})
        elif r["kind"] == "Import":
            rows.append({**r, "def_line": r["start"] or 0})
    return rows


def disagreements(rnd: Round) -> str:
    """Every scored item where code-intel's verdict differs from the label or from Skylos's (DEV rounds only)."""
    if rnd.split != "dev":
        raise SystemExit(f"{rnd.name} is HELD-OUT: per-item lists are DEV only")
    scores, present = scored([rnd], ["code-intel", "skylos"])
    if present != ["code-intel", "skylos"]:
        raise SystemExit(f"need cached code-intel and skylos runs on {rnd.name}")
    s = scores[0]
    lines = [
        f"### {rnd.name}: items where code-intel disagrees with the label or with Skylos",
        "",
        "| item | repo | file:line | kind | symbol | label | code-intel | skylos | code-intel status: reason / detail / evidence |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for case in rnd.cases:
        rows = _ci_rows(rnd, case)
        for it in rnd.items_of(case.repo):
            if not it.scored:
                continue
            ci = "dead" if s.hit("code-intel", it) else "alive"
            sk = "dead" if s.hit("skylos", it) else "alive"
            if ci == it.label and ci == sk:
                continue
            want = _last_part(it.symbol)
            if it.group == "definition":
                near = [
                    r
                    for r in rows
                    if r["kind"] != "Import" and r["file"] == it.file and r["name"] == want and abs(r["def_line"] - it.line) <= 2
                ]
            else:
                near = [
                    r
                    for r in rows
                    if r["kind"] == "Import"
                    and r["file"] == it.file
                    and want in (_last_part(r["name"]), r["qualname"])
                    and abs(r["def_line"] - it.line) <= 10
                ]
            if near:
                r = min(near, key=lambda r: abs(r["def_line"] - it.line))
                note = " / ".join(str(x) for x in (r.get("status") or "alive", r.get("reason"), r.get("detail"), r.get("evidence")) if x)
            else:
                note = "no code-intel node" if it.group == "definition" else "no unused-import finding"
            note = note.replace("|", "\\|").replace("\n", " ")[:300]
            lines.append(
                f"| {it.item_id} | {case.repo} | {it.file}:{it.line} | {it.kind} | `{it.symbol}` | {it.label} | {ci} | {sk} | {note} |"
            )
    return "\n".join(lines) + "\n"


# ----------------------------------------------------------------------------------------------- CLI


def _arm_names(arg: str) -> list[str]:
    """The arms a comma-separated --tools value names; a name from before 2026-12-16 means its arm."""
    renamed = {old: new for new, old in LEGACY_ARMS.items()}
    return [renamed.get(t, t) for t in arg.split(",") if t]


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.dead.groundtruth", description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("validate", help="rescore the benchmark's published raw outputs and compare with its published scores")
    p.add_argument("--round", default="all")
    p = sub.add_parser("fetch-bench", help="download the benchmark at its pinned commit")
    p.add_argument("--slug", required=True, help="OWNER/REPO of the benchmark on GitHub")
    p = sub.add_parser("fetch", help="download a round's repositories at their pinned commits")
    p.add_argument("--round", required=True)
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("run", help="run arms on a round and cache their findings")
    p.add_argument("--round", required=True)
    p.add_argument("--tools", default=",".join(COMPETITORS))
    p.add_argument("--allow-heldout", action="store_true", help="let code-intel run on a HELD-OUT round (once per release candidate)")
    p = sub.add_parser("score", help="tp / fp / fn, precision, recall and F1 of cached runs")
    p.add_argument("--round", nargs="*", default=[])
    p.add_argument("--split", choices=sorted(SPLITS))
    p.add_argument("--tools", default=",".join(TOOLS))
    p.add_argument("--published", action="store_true", help="add the benchmark's published scores of the competitors")
    p.add_argument("--per-round", action="store_true")
    p.add_argument("--overlay", type=Path, help="directory of <round>.json label overlays: score a secondary label set")
    p = sub.add_parser("compare", help="paired bootstrap of F1(a) - F1(b)")
    p.add_argument("--split", choices=sorted(SPLITS))
    p.add_argument("--round", nargs="*", default=[])
    p.add_argument("--a", required=True)
    p.add_argument("--b", required=True)
    p.add_argument("--overlay", type=Path, help="directory of <round>.json label overlays: score a secondary label set")
    p = sub.add_parser("disagreements", help="per-item list where code-intel disagrees with the label or Skylos (DEV only)")
    p.add_argument("--round", required=True)
    args = ap.parse_args(argv)

    if args.cmd == "validate":
        return validate(rounds_of(args.round))
    if args.cmd == "fetch-bench":
        fetch_bench(args.slug)
        return 0
    if args.cmd == "fetch":
        for name in rounds_of(args.round):
            fetch_round(load_round(name), args.force)
        return 0
    if args.cmd == "run":
        tools = _arm_names(args.tools)
        unknown = set(tools) - set(RUNNERS)
        if unknown:
            raise SystemExit(f"unknown tools {sorted(unknown)}: {', '.join(RUNNERS)}")
        for name in rounds_of(args.round):
            run_round(load_round(name), tools, args.allow_heldout)
        return 0
    if args.cmd == "disagreements":
        for name in rounds_of(args.round):
            print(disagreements(load_round(name)))
        return 0
    names = [n for r in args.round for n in rounds_of(r)] + (list(SPLITS[args.split]) if args.split else [])
    if not names:
        raise SystemExit("give --round or --split")
    rounds = [load_round(n, args.overlay) for n in dict.fromkeys(names)]
    if args.cmd == "score":
        print(score_report(rounds, _arm_names(args.tools), args.published, args.per_round))
    elif args.cmd == "compare":
        a, b = _arm_names(f"{args.a},{args.b}")
        print(compare(rounds, a, b))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
