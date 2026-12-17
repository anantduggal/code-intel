#!/usr/bin/env python3
"""R7 (BEAT_SOTA A15/A16) tasks: one per SWE-bench Verified instance, where the agent must FIX the issue.

The rows come from the pinned Verified parquet (r7/fetch_verified.py: one HF revision, one sha256), the same file
swebench 5.0.2 grades with; the ids from a frozen list (A16's H1 DEV 22 first). Each task is the issue as the agent
sees it (no hints, as in SWE-bench), the base commit as its fixture, and as evidence the FAIL_TO_PASS tests that
decide "resolved". They are written to eval/agent_ab/resolve/, apart from the localization tasks, with their own
fixtures file:

    python eval/agent_ab/r7_tasks.py --parquet r7/data/verified.parquet --ids r7/h1_dev_django.txt --split dev \\
        --strata <a16_strata.jsonl> --out eval/agent_ab/resolve
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

import pyarrow.parquet as pq
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from a11_tasks import _slug, load_strata  # one slug and one strata reader for every task set
from resolve import RESOLVE_QUESTION, RESOLVE_SPEC
from swe_loc import _readable, _write_task


def load_rows(parquet: Path, ids_file: Path) -> list[dict]:
    """The rows named by the id list, in id order; a missing id is an error, not a skip."""
    ids = sorted({x.strip() for x in ids_file.read_text().splitlines() if x.strip()})
    rows = {r["instance_id"]: r for r in pq.read_table(parquet).to_pylist() if r["instance_id"] in ids}
    missing = [i for i in ids if i not in rows]
    if missing:
        raise SystemExit(f"{len(missing)} ids are not in {parquet.name}, e.g. {missing[:3]}")
    return [rows[i] for i in ids]


def _sha16(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()[:16]


def fixture_name(r: dict) -> str:
    return f"{_slug(r['repo'].split('/')[1])}-{r['base_commit'][:7]}"


def fixture(r: dict) -> dict:
    owner, repo = r["repo"].split("/")
    return {
        "url": f"https://github.com/{owner}/{repo}",
        "sha": r["base_commit"],
        "tag": r["base_commit"][:7],
        "dir": repo,
        "describe": f"{owner}/{repo} at commit {r['base_commit'][:7]} (version {r['version']})",
    }


def make_task(r: dict, split: str, provenance: str, strata: list[str] | None) -> dict:
    f2p = json.loads(r["FAIL_TO_PASS"]) if isinstance(r["FAIL_TO_PASS"], str) else list(r["FAIL_TO_PASS"])
    return {
        "id": f"r7-{_slug(r['instance_id'])}",
        "repo": fixture_name(r),
        "class": "resolve",
        "tier": "r7",
        "split": split,
        "language": "python",
        "strata": strata or [],
        "source": f"swe-bench-verified {r['instance_id']}",
        "issue": r["problem_statement"],
        "question": RESOLVE_QUESTION.format(issue=_readable(r["problem_statement"])),
        "answer_spec": RESOLVE_SPEC,
        "scoring": {"metric": "swebench"},
        "truth": {
            "items": [],
            "instance_id": r["instance_id"],
            "source": "swe-bench-verified",
            "evidence": [f"FAIL_TO_PASS: {t}" for t in f2p],
            "method": f"SWE-bench's own tests grade the patch (swebench 5.0.2, {provenance}).",
        },
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--parquet", required=True, type=Path)
    ap.add_argument("--ids", required=True, type=Path)
    ap.add_argument("--split", required=True, choices=["dev", "held-out"])
    ap.add_argument("--strata", type=Path, default=None, help="the LOC lane's a16_strata.jsonl")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    sources = [a.parquet, a.ids, *([a.strata] if a.strata else [])]
    provenance = ", ".join(f"{f.name} sha256 {_sha16(f)}" for f in sources)
    strata = load_strata(a.strata)
    a.out.mkdir(parents=True, exist_ok=True)
    rows = load_rows(a.parquet, a.ids)
    for r in rows:
        task = make_task(r, a.split, provenance, strata.get(r["instance_id"]))
        _write_task(a.out / f"{task['id']}.yaml", task, r["instance_id"])
    fx_file = a.out / "fixtures.yaml"
    have = yaml.safe_load(fx_file.read_text()) if fx_file.exists() else {}
    have = {**(have or {}), **{fixture_name(r): fixture(r) for r in rows}}
    tmp = fx_file.with_suffix(".tmp")
    tmp.write_text("# R7 fixtures (r7_tasks.py): one per SWE-bench base commit.\n" + yaml.safe_dump(have, sort_keys=False, width=118))
    os.replace(tmp, fx_file)
    print(f"{len(rows)} tasks -> {a.out} ({provenance})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
