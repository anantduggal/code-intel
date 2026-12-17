"""Compare the staged identifier shortlist with history and either signal alone on masked changes."""

import argparse
import json
from dataclasses import asdict, dataclass
from pathlib import Path

from code_intel.advanced.gitutil import run_git
from code_intel.companions.identifiers import combine, identifier_matches
from eval.companions.replay import PINS, Trial, _interval, replay


@dataclass
class Comparison(Trial):
    """Preserve the original mask and baseline alongside both new shortlists."""

    tokens: list[str]
    mixed: list[str]


def compare(repo: Path, trial: Trial) -> Comparison:
    """Scan only the parent tree and the visible diff, including cases where history abstains."""
    parent = trial.commit + "^"
    tree = run_git(repo, "ls-tree", "-r", "--name-only", "-z", parent)
    candidates = set(tree.rstrip("\0").split("\0")) - set(trial.seeds)
    matches = identifier_matches(repo, parent, candidates, edit=(trial.commit, trial.seeds))
    tokens = list(matches)[:3]
    return Comparison(**asdict(trial), tokens=tokens, mixed=combine(trial.suggestions, tokens))


def report(label: str, trials: list[Trial]) -> None:
    """Give paired intervals for recovery and report the single-file control separately."""
    rows = [r for r in trials if r.hidden]
    print(label, "multi", len(rows), "single", len(trials) - len(rows))
    for arm in ("suggestions", "tokens", "mixed"):
        hits = sum(r.hidden in getattr(r, arm) for r in rows)
        noise = sum(r.hidden is None and bool(getattr(r, arm)) for r in trials)
        print(arm, hits, "hits, singles with suggestions", noise)
        if rows and arm != "mixed":
            print("mixed minus", arm, "95% CI", _interval(rows, arm, "mixed"))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in PINS:
        parser.add_argument(f"--{name}", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    pooled: list[Trial] = []
    with args.output.open("x") as out:
        for name in PINS:
            if root := getattr(args, name):
                # Reuse Click development masks. Move other pins before all previous evaluation windows.
                cases = replay(name, root, offset=0 if name == "click" else 800)
                batch: list[Trial] = [compare(root, case) for case in cases]
                for row in batch:
                    print(json.dumps(asdict(row)), file=out)
                report(name, batch)
                if name != "click":
                    pooled.extend(batch)
    if len({r.project for r in pooled}) > 1:
        report("held-out pooled", pooled)
