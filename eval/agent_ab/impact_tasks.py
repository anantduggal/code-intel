#!/usr/bin/env python3
"""Generate impact tasks ("if X changed, what could break through calls, N levels up?") from a compiler-grade call
graph, never from code-intel's own.

Why a generator: the agent-level impact bar needs at least 60 held-out tasks over at least 4 repos and more than one
language. Hand-written tasks do not scale to that, and a hand-picked target can be chosen, even unknowingly, because
one arm does well on it. So targets come from a fixed rule, and truth from an oracle:
- Go: golang.org/x/tools callgraph -algo=static (callgraph_go.py);
- Rust: rust-analyzer's SCIP index (callgraph_scip.py);
- any other indexer that writes the same normalized JSON.

Each rule was PRE-REGISTERED in the lane STATUS before any run on its tasks. Its constants are in RULES below; never
tune them on results (a changed rule gets a new name).
- A target is a non-test, uniquely named function or method, not an entry point (`main`, `init`), with 2..8 distinct
  non-test direct callers.
- impact2 (2026-12-16): 3..25 non-test functions within two levels of callers. Candidates are ordered by
  sha256("<fixture>:<file>:<qual>"), at most one target per file.
- deep3 (2026-12-17): 15..80 non-test functions within three levels of callers, the third level adding at least 5.
  Two levels left grep-only agents near F1 1.0 (imp3-b), so this set asks for the hops a grep agent must chase by
  hand. Candidates are ordered by sha256("impact3:<fixture>:<file>:<qual>"), at most two targets per file. (Not
  "impact3": the hand-written click-impact3-* tasks already ask three levels, and ids must not mix.)
- Up to --n targets per fixture. A task is HELD-OUT iff int(sha256(task id)[:8], 16) % 3 != 0, else DEV.

Truth is every non-test function or method within the rule's levels of callers, excluding the target itself; an
ambiguous name in it drops the target, since it cannot be graded. Each item carries one oracle call site as evidence
(`file:line <code> (Caller -> Callee)`: where it calls the level below), which check_tasks.py verifies against the
subject's source. Scored as F1@k with k = max(10, |truth|): a k below the truth size caps a perfect answer below 1,
which happened to a Django task at k 10.

    python eval/agent_ab/impact_tasks.py --callgraph chi.json --n 15 --out eval/agent_ab/tasks \\
        --fixtures eval/agent_ab/fixtures.yaml --describe "go-chi/chi v5.5.0, a Go HTTP router" [--rule deep3]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path
from typing import NamedTuple

import yaml


class Rule(NamedTuple):
    """One pre-registered selection rule."""

    name: str  # in task ids: <fixture>-<name>-<qual>
    depth: int  # levels of callers in the truth
    d1: tuple[int, int]  # distinct non-test direct callers, inclusive
    reach: tuple[int, int]  # distinct non-test functions within `depth` levels, inclusive
    last_min: int  # functions the deepest level must add (0: no floor)
    per_file: int  # targets per file at most
    salt: str  # prefix of the order hash
    levels: str  # the question's account of the levels


RULES = {
    "impact2": Rule(
        name="impact2",
        depth=2,
        d1=(2, 8),
        reach=(3, 25),
        last_min=0,
        per_file=1,
        salt="",
        levels="up to two levels: the ones that call it directly, and the ones that call one of those direct callers",
    ),
    "deep3": Rule(
        name="deep3",
        depth=3,
        d1=(2, 8),
        reach=(15, 80),
        last_min=5,
        per_file=2,
        salt="impact3:",
        levels="up to three levels: the ones that call it directly, the ones that call one of those direct callers, "
        "and the ones that call one of those second-level callers",
    ),
}
ENTRY_POINTS = {"main", "init", "_start"}

SCOPE = {
    "go": "the non-test code (not `_test.go` files, `_examples/` or `examples/`)",
    "rust": "the library and binary code (not tests, `#[cfg(test)]` modules, benches or examples)",
    "python": "the non-test code (not tests or examples)",
    "typescript": "the non-test code (not tests, examples or type declaration files)",
    "java": "the main source tree (not tests)",
}
RESOLUTION = {
    "go": "a direct call, or a method call on a concrete type; a call through an interface or a function value does not count",
    "rust": "as rust-analyzer resolves it; a trait method called through a generic or a `dyn` value counts as a call "
    "of the trait's method, not of an impl",
    "python": "a call that resolves to that function or method, including through `self.`",
    "typescript": "a call, `new` or JSX use that the TypeScript checker resolves to it",
    "java": "a call the compiler resolves to that method or constructor",
}
QUESTION = (
    "If the behaviour of `{qual}` (defined in `{file}`) changed, which functions and methods in {scope} could be "
    "affected through calls, {levels}? Count only explicit calls in the source code ({resolution}). Do not count the "
    "function itself."
)
ANSWER_SPEC = "List the affected functions and methods as path:QualifiedName, a method as `Type.method` (no package or crate path)."


def _sha(s: str) -> str:
    return hashlib.sha256(s.encode()).hexdigest()


def split_of(task_id: str) -> str:
    return "held-out" if int(_sha(task_id)[:8], 16) % 3 != 0 else "dev"


def _slug(qual: str) -> str:
    s = re.sub(r"([a-z0-9])([A-Z])", r"\1-\2", qual)
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def select(cg: dict, n: int, rule: Rule = RULES["impact2"]) -> list[dict]:
    """The pre-registered rule: targets, each with its truth set and one evidence row per item."""
    defs = {d["id"]: d for d in cg["defs"]}
    callers = _callers(cg["calls"], defs)
    cands = [c for d in defs.values() if (c := _candidate(cg["fixture"], d, defs, callers, rule))]
    return _per_file(sorted(cands, key=lambda c: c["order"]), n, rule.per_file)


def _callers(calls: list[dict], defs: dict[str, dict]) -> dict[str, dict[str, dict]]:
    """callee -> non-test caller -> its first call site (by file, line). Recursion is not a caller."""
    live = {i for i, d in defs.items() if not d.get("test")}
    callers: dict[str, dict[str, dict]] = {}
    for c in sorted(calls, key=lambda c: (c["file"], c["line"])):
        if c["caller"] in live and c["callee"] in defs and c["caller"] != c["callee"]:
            callers.setdefault(c["callee"], {}).setdefault(c["caller"], c)
    return callers


def _levels(target: str, callers: dict[str, dict[str, dict]], depth: int) -> list[set[str]]:
    """The functions first reached at each level of callers (level 1: the direct callers), never the target."""
    seen, frontier, levels = {target}, {target}, []
    for _ in range(depth):
        frontier = {c for x in frontier for c in callers.get(x, {})} - seen
        levels.append(frontier)
        seen |= frontier
    return levels


def _is_target_kind(d: dict) -> bool:
    """A non-test, uniquely named function or method that is not an entry point."""
    return (
        not d.get("test") and not d.get("dup") and d["qual"].split(".")[-1] not in ENTRY_POINTS and d.get("kind") in ("function", "method")
    )


def _fits(rule: Rule, levels: list[set[str]], reach: set[str]) -> bool:
    """The rule's counts: direct callers, everything within its levels, and what the deepest level adds."""
    return rule.d1[0] <= len(levels[0]) <= rule.d1[1] and rule.reach[0] <= len(reach) <= rule.reach[1] and len(levels[-1]) >= rule.last_min


def _candidate(fixture: str, d: dict, defs: dict[str, dict], callers: dict[str, dict[str, dict]], rule: Rule) -> dict | None:
    """The target d with its levels of callers, when their counts fit the rule and every name can be graded."""
    if not _is_target_kind(d):
        return None
    levels = _levels(d["id"], callers, rule.depth)
    reach = set().union(*levels)
    if not _fits(rule, levels, reach) or any(defs[x].get("dup") for x in reach):
        return None  # an ambiguous name cannot be graded

    def pos(i: str) -> tuple[str, int]:
        return defs[i]["file"], defs[i]["line"]

    truth = sorted(reach, key=pos)
    return {
        "target": d,
        "truth": [defs[x] for x in truth],
        "d1": len(levels[0]),
        "levels": [len(lv) for lv in levels],
        "rule": rule,
        "defs": defs,
        "evidence": {x: _call_site(x, d["id"], levels, callers, pos) for x in truth},
        "order": _sha(f"{rule.salt}{fixture}:{d['file']}:{d['qual']}"),
    }


def _call_site(x: str, target: str, levels: list[set[str]], callers: dict[str, dict[str, dict]], pos) -> dict:
    """Where x calls the target, or (further up) the first function of the level below that it calls."""
    if x in levels[0]:
        return callers[target][x]
    below = next(levels[i - 1] for i in range(1, len(levels)) if x in levels[i])
    via = min((y for y in below if x in callers.get(y, {})), key=pos)
    return callers[via][x]


def _per_file(cands: list[dict], n: int, per_file: int) -> list[dict]:
    """The first n candidates, at most per_file from one file, so one busy file cannot fill a repo's quota."""
    picked, files = [], {}
    for c in cands:
        f = c["target"]["file"]
        if files.get(f, 0) >= per_file:
            continue
        files[f] = files.get(f, 0) + 1
        picked.append(c)
        if len(picked) == n:
            break
    return picked


def task_id(fixture: str, target: dict, taken: set[str], rule: str = "impact2") -> str:
    """``<fixture>-<rule>-<qual>``; when that is taken, the target's file stem is added, and when that is taken too
    (chrono's ``parseDuration`` in each locale's ``constants.ts``), its path. A task file is never written twice."""
    base, file = f"{fixture}-{rule}-{_slug(target['qual'])}", Path(target["file"])
    for tid in (base, f"{base}-{_slug(file.stem)}", f"{base}-{_slug(str(file.with_suffix('')))}"):
        if tid not in taken:
            taken.add(tid)
            return tid
    raise SystemExit(f"no free task id for {file}:{target['qual']}")


def _method(c: dict) -> str:
    """How many callers each level holds, in the words impact2's tasks have always used for two levels."""
    n = c["levels"]
    if len(n) == 2:
        return f"Depth-2 callers in the non-test code: {n[0]} direct, {n[1]} more one level up."
    more = ", ".join(f"{k} at level {i}" for i, k in enumerate(n[1:], start=2))
    return f"Depth-{len(n)} callers in the non-test code: {n[0]} direct, {more}."


def to_task(cg: dict, c: dict, taken: set[str]) -> dict:
    t, defs, lang, rule = c["target"], c["defs"], cg["language"], c["rule"]
    tid = task_id(cg["fixture"], t, taken, rule.name)
    items = [f"{d['file']}:{d['qual']}" for d in c["truth"]]
    ev = []
    for d in c["truth"]:
        row = c["evidence"][d["id"]]
        callee = defs[row["callee"]]["qual"]
        ev.append(f"{row['file']}:{row['line']} {row['text'][:80]} ({d['qual']} -> {callee})")
    return {
        "id": tid,
        "repo": cg["fixture"],
        "class": "impact",
        "tier": "generated",
        "split": split_of(tid),
        "source": f"impact_tasks.py rule on {cg['oracle']}",
        "question": QUESTION.format(qual=t["qual"], file=t["file"], scope=SCOPE[lang], levels=rule.levels, resolution=RESOLUTION[lang]),
        "answer_spec": ANSWER_SPEC,
        "scoring": {"metric": "f1_at_k", "k": max(10, len(items))},
        "truth": {
            "items": items,
            "source": "oracle",
            "method": f"{cg['oracle']}, made by: {cg['made_by']}. {_method(c)} Target chosen by the "
            "pre-registered rule in impact_tasks.py; no hand edits.",
            "evidence": ev,
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--callgraph", required=True, help="normalized call-graph JSON")
    ap.add_argument("--n", type=int, required=True, help="tasks for this fixture")
    ap.add_argument("--out", required=True, help="task directory")
    ap.add_argument("--fixtures", required=True, help="fixtures.yaml; the fixture is added when missing")
    ap.add_argument("--describe", required=True, help="the subject, as the prompt names it")
    ap.add_argument("--rule", choices=sorted(RULES), default="impact2", help="the pre-registered selection rule")
    a = ap.parse_args()
    cg = json.loads(Path(a.callgraph).read_text())
    picked = select(cg, a.n, RULES[a.rule])
    taken = {p.stem for p in Path(a.out).glob("*.yaml")}
    for c in picked:
        task = to_task(cg, c, taken)
        Path(a.out, f"{task['id']}.yaml").write_text(yaml.safe_dump(task, sort_keys=False, width=118, allow_unicode=True))
        print(f"{task['split']:8} {task['id']} ({c['d1']} direct, {len(task['truth']['items'])} items)")
    fx_path = Path(a.fixtures)
    fixtures = yaml.safe_load(fx_path.read_text()) or {}
    if cg["fixture"] not in fixtures:
        entry = {cg["fixture"]: {"url": cg["repo_url"], "sha": cg["sha"], "tag": cg.get("tag") or cg["sha"][:7], "describe": a.describe}}
        with fx_path.open("a") as f:
            f.write(yaml.safe_dump(entry, sort_keys=False, width=118))
    print(f"{len(picked)} tasks for {cg['fixture']} (rule {a.rule} allowed {a.n})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
