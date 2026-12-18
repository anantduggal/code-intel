"""The unit-review miss walk beside an earlier one: the same missed golds classified by both, counts only.

    python -m eval.review.unit_misswalk_beside --old old_walk.py --runs runs.jsonl [--near 10] [--top 5] [--out counts.json]

``--old``: an earlier ``eval/review/unit_misswalk.py`` (``git show <sha>:eval/review/unit_misswalk.py > old_walk.py``).
``--runs``: one line per draw, ``{"answer", "coverage", "gold", "events"?, "arm"?}``: the walk's own inputs, as paths
(a relative one from the runs file's folder). A draw's arm is its ``arm``, else its review's graph setting
(``stats.unit_review.graph``).

Per arm it prints the stage × stage table (rows: the old walk's first loss, columns: this walk's), the read × read
table of the draws with events, and why rows moved, by this walk's reading:

- ``raised_elsewhere``: some unit raised the gold, not the unit its coverage row names (or the row names none);
- ``verify_elsewhere``: old merged-away, now verify (the drop was filed under another unit, or placed in none);
- ``pre_existing_at_base`` / ``pre_existing_graded``: newly pre-existing; a verify record at the gold says the base had
  it, or none does (grounding graded it so);
- ``diff_only``: newly grounding with no gate record at the gold (the no-graph arm's "not on the change" note);
- ``read_cut`` / ``read_failed`` / ``read_parse``: the old walk read the gold's lines and this one does not; some print
  of them was cut by Codex before the model saw it, else failed (no such file, or an empty output), else no command
  printed them (a search through a
  ``| cat``, another segment's range, a pattern that reads as ``cat``).

A draw either walk refuses (stand-in coverage, the other graph setting, a malformed gold) is counted by its message and
left out. No path, line or text of a gold is printed: counts only.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

from eval.review import unit_misswalk as uw

READS = ("lines", "file", "none")


def load_walk(path: str) -> ModuleType:
    """An earlier walk, loaded from its file under a name of its own (it imports the standard library only). It is
    registered first: a dataclass with string annotations looks its module up."""
    name = "unit_misswalk_old"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ValueError(f"--old: not a Python module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@dataclass(frozen=True)
class Draw:
    """One draw's walk inputs, read once and given to both walks."""

    arm: str
    answer: dict[str, Any]
    coverage: list[dict[str, Any]]
    gold: list[dict[str, Any]]
    events: list[str] | None


def draws(runs: str) -> Iterator[Draw]:
    """The draws a runs file names, its relative paths read from its own folder."""
    base = Path(runs).parent
    for run in uw._jsonl(runs):
        answer = json.loads((base / run["answer"]).read_text())
        graph = ((answer.get("stats") or {}).get("unit_review") or {}).get("graph")
        events = uw._event_lines(str(base / run["events"])) if run.get("events") else None
        coverage, gold = uw._jsonl(str(base / run["coverage"])), uw._jsonl(str(base / run["gold"]))
        yield Draw(str(run.get("arm") or f"graph={graph}"), answer, coverage, gold, events)


def classify(walk: ModuleType, draw: Draw, *, near: int, top: int) -> list[dict[str, Any]]:
    """*draw*'s gold rows as *walk* classifies them, through its own readers."""
    commands = walk.reads(draw.events) if draw.events is not None else None
    return walk.walk(draw.answer, walk.coverage_rows(draw.coverage), draw.gold, commands, near=near, top=top)


def _read_lost(commands: Sequence[uw.Ran], span: uw.Span) -> str:
    """Why no command put *span*'s lines in front of the model, by this walk: cut, failed, or never printed."""
    path, a, b = span
    printed = [c for c in commands if uw.names(c.text, path) and any(x <= b and a <= y for x, y in uw.prints(c.text, path))]
    if any(not uw._failed(c, path) for c in printed):  # it showed something: Codex's cut took the gold's lines
        return "read_cut"
    return "read_failed" if printed else "read_parse"


def why(draw: Draw, old: dict[str, Any], new: dict[str, Any], commands: Sequence[uw.Ran], near: int) -> list[str]:
    """The reasons, of the module's list, that one gold row moved between the two walks."""
    span, units, stats = uw.gold_span(new), uw.unit_records(draw.answer), draw.answer.get("stats") or {}
    out = ["raised_elsewhere"] if new["raised_by"] and new["unit"] not in new["raised_by"] else []
    if (old["where"], new["where"]) == ("merged-away", "verify"):
        out.append("verify_elsewhere")
    if new["where"] == "pre-existing" != old["where"]:
        base = [v for v in uw.verify_records(draw.answer, units) if uw.at(v, span, near) and str(v.get("at_base")).lower() == "yes"]
        out.append("pre_existing_at_base" if base else "pre_existing_graded")
    if new["where"] == "grounding" != old["where"] and not any(uw.at(i, span, near) for i in stats.get("pre_gate_issues") or []):
        out.append("diff_only")
    if old.get("read") == "lines" and new.get("read") not in (None, "lines"):
        out.append(_read_lost(commands, span))
    return out


@dataclass
class Arm:
    """One arm's counts."""

    rows: int = 0
    stage: Counter[tuple[str, str]] = field(default_factory=Counter)
    read: Counter[tuple[str, str]] = field(default_factory=Counter)
    why: Counter[str] = field(default_factory=Counter)

    def to_dict(self) -> dict[str, Any]:
        def nest(c: Counter[tuple[str, str]]) -> dict[str, dict[str, int]]:
            out: dict[str, dict[str, int]] = defaultdict(dict)
            for (a, b), n in sorted(c.items()):
                out[a][b] = n
            return dict(out)

        return {"rows": self.rows, "stage": nest(self.stage), "read": nest(self.read), "why": dict(sorted(self.why.items()))}


def beside(old: ModuleType, runs: Iterator[Draw], *, near: int, top: int) -> tuple[dict[str, Arm], Counter[str]]:
    """Every draw's gold rows by both walks: per arm the stage and read transitions and the reasons; refusals apart."""
    arms: dict[str, Arm] = defaultdict(Arm)
    refused: Counter[str] = Counter()
    for draw in runs:
        try:
            pairs = list(zip(classify(old, draw, near=near, top=top), classify(uw, draw, near=near, top=top), strict=True))
        except ValueError as e:
            refused[str(e).split(":")[0]] += 1
            continue
        commands = uw.reads(draw.events) if draw.events is not None else []
        arm = arms[draw.arm]
        for a, b in pairs:
            arm.rows += 1
            arm.stage[a["where"], b["where"]] += 1
            if b.get("read") is not None:
                arm.read[str(a.get("read")), b["read"]] += 1
            arm.why.update(why(draw, a, b, commands, near))
    return dict(arms), refused


def table(counts: Counter[tuple[str, str]], order: Sequence[str]) -> str:
    """A counts table: rows the old walk's labels, columns this walk's, each in *order* (then any other)."""
    olds = [s for s in order if any(a == s for a, _ in counts)] + sorted({a for a, _ in counts} - set(order))
    news = [s for s in order if any(b == s for _, b in counts)] + sorted({b for _, b in counts} - set(order))
    width = max([len("old \\ new"), *map(len, olds)])
    head = "old \\ new".ljust(width) + "".join(f"  {s:>{max(len(s), 3)}}" for s in news)
    body = [a.ljust(width) + "".join(f"  {counts[a, b] or '.':>{max(len(b), 3)}}" for b in news) for a in olds]
    return "\n".join([head, *body])


def render(arms: dict[str, Arm], refused: Counter[str], old: ModuleType) -> str:
    order = [*uw.STAGES, *(s for s in getattr(old, "STAGES", ()) if s not in uw.STAGES)]
    out = []
    for name, arm in sorted(arms.items()):
        out += [f"== {name}: {arm.rows} gold rows", table(arm.stage, order)]
        if arm.read:
            out += ["read:", table(arm.read, [*READS, "None"])]
        out.append("why: " + (", ".join(f"{k} {n}" for k, n in sorted(arm.why.items())) or "-"))
    if refused:
        out.append("refused draws: " + ", ".join(f"{k} ({n})" for k, n in sorted(refused.items())))
    return "\n".join(out)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.review.unit_misswalk_beside",
        description="The unit-review miss walk beside an earlier one, on the same draws: counts only.",
    )
    parser.add_argument("--old", required=True, help="an earlier eval/review/unit_misswalk.py")
    parser.add_argument("--runs", required=True, help='JSON lines, one per draw: {"answer", "coverage", "gold", "events"?, "arm"?}')
    parser.add_argument("--near", type=int, default=10, help="the scorer's location window, in lines (default 10)")
    parser.add_argument("--top", type=int, default=5, help="how many issues the scorer reads (default 5)")
    parser.add_argument("--out", help="also write the counts as JSON here")
    args = parser.parse_args(argv)
    old = load_walk(args.old)
    arms, refused = beside(old, draws(args.runs), near=args.near, top=args.top)
    print(render(arms, refused, old))
    if args.out:
        counts = {"arms": {k: v.to_dict() for k, v in sorted(arms.items())}, "refused": dict(refused)}
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(counts, indent=1) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
