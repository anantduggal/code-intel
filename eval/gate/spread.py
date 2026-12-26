"""A version that is a little slower in every project: no project alone shows it, ten of them do. In the job of a project it keeps what its steps took, and
after all of them it takes, for each language and each kind of work, the middle over the projects::

    python3 spread.py --of shop base.json.gz new.json.gz --named NAMED.. > seconds.json
    python3 spread.py FOLDER                                every seconds.json below it; it ends with 1 where a middle is too high

A change that has to cost more names it: ``typescript | spread | build | it reads the settings * | 1``."""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path
from statistics import median
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
from judge import OVER, QUESTIONS, Fault, Named, parts

#: Seconds of the processor from which on a step says something
SOME = 3
#: So many projects have to be there. Fewer move by chance as far as a real loss
PROJECTS = 8
#: How many times as long each kind of work may take. Languages that a group did not touch moved by chance up to 1.04, and an update up to 1.06; the
#: group that made TypeScript slower took 1.06 to 1.07 for builds and reviews and 1.18 for an update, in both of two trials
LIMITS = {"build": 1.05, "review": 1.05, "questions": 1.05, "update": 1.1}


def kind(step: str) -> str | None:
    """None for a step in which the two sides do not do the same work: one of them takes over the graph of the other."""
    last = step.rpartition(": ")[2].removesuffix(", for a person")
    if step.startswith(OVER):
        return None
    if step == QUESTIONS:
        return "questions"
    return {"build": "build", "before": "build", "update": "update", "diff-impact": "review", "pr": "review", "review": "review"}.get(last)


def of(project: str, base: dict[str, Any], new: dict[str, Any]) -> dict[str, float]:
    """How many times as long each kind of work took in one project, the middle of its steps."""
    times: dict[str, list[float]] = defaultdict(list)
    for step, before in base["ran"].items():
        after = new["ran"].get(step, {})
        if (what := kind(step)) and before["end"] == after.get("end") == "ok" and before["cpu"] >= SOME:
            times[what].append(after["cpu"] / before["cpu"])
    return {what: median(each) for what, each in times.items()}


def judged(records: list[dict[str, Any]]) -> tuple[list[Fault], list[str]]:
    """What speaks against the version, and every middle in words. A record: ``language``, ``project``, ``took``, ``named``."""
    faults, said = [], []
    took: dict[tuple[str, str], dict[str, float]] = defaultdict(dict)
    for record in records:
        for what, times in record["took"].items():
            took[record["language"], what][record["project"]] = times
    names = {Named.read(line) for record in records for line in record["named"]}
    for (language, what), each in sorted(took.items()):
        slowest = ", ".join(f"{project} {each[project]:.2f}" for project in sorted(each, key=each.__getitem__, reverse=True)[:3])
        middle = median(each.values())
        text = f"{middle:.3f} times as long, the middle of {len(each)} projects; {slowest}"
        is_judged = len(each) >= PROJECTS
        said.append(f"{language}, {what}: {text}" + ("" if is_judged else " (too few to judge)"))
        fault = Fault("spread", what, text)
        if is_judged and middle > LIMITS[what] and not any(name.covers(language, fault) for name in names):
            faults.append(Fault("spread", f"{language}, {what}", text))
    return faults, said


def main(asked: list[str]) -> int:
    here = Path(__file__).resolve().parent
    if asked[0] == "--of":
        project, base, new = asked[1], *(parts(Path(path)) for path in asked[2:4])
        language = next(
            each["language"] for each in json.loads((here / "projects.json").read_text()) if each["name"] == project.partition(": ")[0]
        )
        lines = [line for path in asked[5:] for line in Path(path).read_text().splitlines() if line.startswith(f"{language} |")]
        is_real = len(base) == len(new) == 1 and ": " not in project  # what is made is small, and each of its kinds slow in its own way
        print(
            json.dumps({"language": language, "project": project, "took": of(project, base[0], new[0]) if is_real else {}, "named": lines})
        )
        return 0
    trials: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for path in sorted(Path(asked[0]).glob("*/seconds.json")):
        record = json.loads(path.read_text())
        kept = record["project"].replace(":", ",")  # as runs.py writes it
        trials[path.parent.name.removeprefix(f"seconds-{kept}-")].append(record)
    if not trials:
        print("-- no project has said what it took, so nothing is known of the seconds")
    ends = int(not trials)
    for shown, records in trials.items():
        faults, said = judged(records)
        print(
            f"== {shown}: {len(faults)} against it",
            *(f"   {line}" for line in said),
            *(f"-- slower: {f.where} | {f.said}" for f in faults),
            sep="\n",
        )
        ends |= bool(faults)
    return ends


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
