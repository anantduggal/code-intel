#!/usr/bin/env python3
"""Turn BEAT_SOTA A11's frozen multi-language localization records into agent A/B tasks, one fixture per base commit.

Why: R6 and LOC1 moved from 20 Django tasks to a stratified DEV of 10 tasks in each of Python, TS/JS, Go, Java and
Rust (A11). The records, the splits and the gold come from the LOC lane's frozen manifest, never from code-intel:

    python eval/agent_ab/a11_tasks.py --runsets <sets/a11_r6dev.jsonl> --ids <a11_r6dev_50.txt> --split dev \\
        --strata <a16ml_strata.jsonl> --out eval/agent_ab/tasks --fixtures eval/agent_ab/fixtures.yaml

Truth per task:
- ``files``: the non-test source files of the task's language that the gold patch modifies or deletes. file@k is
  scored on these, so a change no function owns still counts.
- ``hunks``: the base-commit line ranges the gold patch changes in those files (A8's "exact point").
- ``items``: the functions that own a changed line (the records' ``edit_functions``: rule A11R-2, pinned tree-sitter
  at the base commit). A task whose change no function owns has none; func@k is then n/a, never 1.0.
- ``file_level_only``: gold files where no function owns the change (module-level code); file@k still counts them.
- ``strata``: the A16 strata (H1 hard, H2 multi-file, H3 unnamed) and A17's V2hard that the LOC lane's strata file
  gives the task.
- ``added_files``: files the fix creates. They cannot be named at the base commit, so they count as ceiling misses.

Re-running on the same records writes the same files (the manifest is frozen; ids sort the output).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
# one prompt for every LOC task, less the Django-calibrated "most fixes edit one" (19 of 49 here edit 4+)
from swe_loc import ANSWER_SPEC, QUESTION_NO_HINT, _readable, _write_task

LANGUAGE = {"python": "Python", "ts": "TypeScript", "js": "JavaScript", "go": "Go", "java": "Java", "rust": "Rust"}
# A11R-2 gold names the parameter types of a name defined more than once in its file (a Java overload, or a Rust
# method with one impl per trait), and such an item matches only the same types (score.py)
OVERLOAD_NOTE = (
    " For a method whose name is defined more than once in its file (an overload, or one impl per trait),"
    " add its parameter types: `path:Type.method(String,int)`."
)
OVERLOAD_LANGUAGES = ("java", "rust")
STRATA = ("H1", "H2", "H3", "V2hard")  # A16, plus A17's HARD label (SWE-rebench V2's own)


def _sha16(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def load(runsets: Path, ids_file: Path) -> list[dict]:
    """The records named by the split file, in id order; a missing id is an error, not a skip."""
    ids = sorted({line.strip() for line in ids_file.read_text().splitlines() if line.strip()})
    rows = {}
    for line in runsets.read_text().splitlines():
        r = json.loads(line)
        if r["instance_id"] in ids:
            rows[r["instance_id"]] = r
    missing = [i for i in ids if i not in rows]
    if missing:
        raise SystemExit(f"{len(missing)} ids have no record, e.g. {missing[:3]}")
    return [rows[i] for i in ids]


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def fixture_name(r: dict) -> str:
    return f"{_slug(r['repo'].split('/')[1])}-{r['base_commit'][:7]}"


def fixture(r: dict) -> dict:
    owner, repo = r["repo"].split("/")
    sha = r["base_commit"]
    return {
        "url": f"https://github.com/{owner}/{repo}",
        "sha": sha,
        "tag": sha[:7],
        "dir": repo,
        "describe": f"{owner}/{repo} at commit {sha[:7]} ({(r.get('created_at') or '')[:7]}), "
        f"a {LANGUAGE.get(r['sublang'], r['sublang'])} project",
    }


def load_strata(path: Path | None) -> dict[str, list[str]]:
    """{instance id: the A16 strata it is in}, from the LOC lane's strata file (it owns the tags)."""
    if path is None:
        return {}
    rows = (json.loads(line) for line in path.read_text().splitlines() if line.strip())
    return {r["instance_id"]: [s for s in STRATA if r.get(s)] for r in rows}


def make_task(r: dict, split: str, provenance: str, strata: list[str] | None = None) -> dict:
    files = sorted(r["gold_files"])
    hunks = [h for h in r["hunks"] if h["path"] in files]
    return {
        "id": f"a11-{r['language']}-{_slug(r['repo'].split('/')[1])}-{r['instance_id'].rsplit('-', 1)[1]}",
        "repo": fixture_name(r),
        "class": "localization",
        "tier": "a11",
        "split": split,
        "language": r["language"],
        "strata": strata or [],
        "source": f"{'+'.join(r['sources'])} {r['instance_id']}",
        "question": QUESTION_NO_HINT.format(issue=_readable(r["problem_statement"])),
        "answer_spec": ANSWER_SPEC + (OVERLOAD_NOTE if r["language"] in OVERLOAD_LANGUAGES else ""),
        "scoring": {"metric": "loc", "k": 10},
        "truth": {
            "items": sorted(r.get("edit_functions") or []),
            "files": files,
            "hunks": hunks,
            "added_files": sorted(r.get("added_files") or []),
            "file_level_only": sorted(r.get("file_level_only") or []),
            "source": "gold-patch",
            "evidence": [
                f"{r['derivation']}, from the gold patch's base-side hunks:",
                *(f"{h['path']}:{h['start']}-{h['end']}" for h in hunks),
            ],
            "method": "the LOC lane's frozen A11 records (" + provenance + "): files = non-test source files of "
            "the task's language that the gold patch modifies or deletes; hunks = the base lines it changes in "
            "them; items = the function or method owning each changed line (rule A11R-2: nested defs roll up, "
            "constructors are methods, a brand-new function is no gold). Never code-intel's own parser.",
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--runsets", required=True, type=Path)
    ap.add_argument("--ids", required=True, type=Path, help="the frozen split: one instance id per line")
    ap.add_argument("--split", required=True, choices=["dev", "held-out"])
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--fixtures", required=True, type=Path)
    ap.add_argument("--strata", type=Path, default=None, help="the LOC lane's a16ml_strata.jsonl")
    a = ap.parse_args()
    provenance = f"{a.ids.name} sha256 {_sha16(a.ids)}, {a.runsets.name} sha256 {_sha16(a.runsets)}"
    records = load(a.runsets, a.ids)
    strata = load_strata(a.strata)
    have = yaml.safe_load(a.fixtures.read_text()) or {}
    new_fx = {}
    for r in records:
        task = make_task(r, a.split, provenance, strata.get(r["instance_id"]))
        _write_task(a.out / f"{task['id']}.yaml", task, r["instance_id"])
        if fixture_name(r) not in have:
            new_fx[fixture_name(r)] = fixture(r)
    if new_fx:  # appended, as swe_loc.py does: the file's comments and order stay
        with a.fixtures.open("a") as f:
            f.write(f"# BEAT_SOTA A11 localization tasks (a11_tasks.py, {a.ids.name}): one fixture per base commit.\n")
            f.write(yaml.safe_dump(new_fx, sort_keys=False, width=118))
    print(f"{len(records)} tasks -> {a.out}, {len(new_fx)} new fixtures ({provenance})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
