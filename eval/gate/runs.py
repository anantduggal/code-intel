"""The runs of the gate, as the outputs of a step of .github/workflows/gate.yml: which projects, and which two versions beside each other.

Without names it is each project that is always asked, and two of the others, drawn by the new commit: a set that never changes is learned by heart.

By hand the inputs say it (BASE, NEW, PROJECTS, AT_ONCE). A trial branch has them in ``trial.json``: ``{"at_once": 20, "pairs": [{"base": ..., "new": ...,
"projects": [...]}]}``, several pairs at once, to see whether the gate stops what once went out broken."""

from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path

HERE = Path(__file__).resolve().parent


def drawn(new: str, others: list[str], many: int = 2) -> list[str]:
    return sorted(others, key=lambda each: hashlib.sha256(f"{new} {each}".encode()).hexdigest())[:many]


def runs(pairs: list[dict], projects: list[dict]) -> list[dict[str, str]]:
    always = [each["name"] for each in projects if not each.get("drawn")]
    others = [each["name"] for each in projects if each.get("drawn")]
    out = []
    for pair in pairs:
        for sha in (pair["base"], pair["new"]):
            if not re.fullmatch(r"[0-9a-f]{40}", sha):
                raise SystemExit(f"no full sha: {sha!r}")
        wanted = pair.get("projects") or [*always, *drawn(pair["new"], others)]
        if other := {each.partition(": ")[0] for each in wanted} - {*always, *others}:
            raise SystemExit(f"not in projects.json: {sorted(other)}")
        two = {"base": pair["base"], "new": pair["new"], "shown": pair.get("shown", pair["new"][:8])}
        # what is kept of a run cannot have a colon in its name
        out += [{"project": each, "kept": each.replace(":", ","), **two} for each in wanted]
    if not out:
        raise SystemExit("nothing to run")
    return out


if __name__ == "__main__":
    known = json.loads((HERE / "projects.json").read_text())
    if os.environ.get("NEW"):
        projects = [each.strip() for each in os.environ.get("PROJECTS", "").split(",") if each.strip()]
        trial = {
            "at_once": int(os.environ.get("AT_ONCE") or 20),
            "pairs": [{"base": os.environ["BASE"], "new": os.environ["NEW"], "projects": projects}],
        }
    else:
        trial = json.loads((HERE / "trial.json").read_text())
    print(f"runs={json.dumps(runs(trial['pairs'], known))}")
    print(f"at_once={trial['at_once']}")
