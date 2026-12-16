#!/usr/bin/env python3
"""Re-parse and re-score a finished batch from its raw transcripts, without re-running the agent.

Use it after a parser change (new metrics) or a truth fix in ``tasks/*.yaml``. The old ``results.jsonl`` is kept
as ``results.jsonl.bak-<time>``; the new file is written next to it and swapped in atomically.

    python eval/agent_ab/reparse.py <batch dir> [--cache <run.py cache>]
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import run  # noqa: E402
from score import extract_answer, score_items  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("batch")
    ap.add_argument("--tasks", nargs="*", default=[str(HERE / "tasks" / "*.yaml")])
    ap.add_argument("--cache", default=str(Path.home() / ".cache" / "code-intel-agent-ab"))
    a = ap.parse_args()
    batch = Path(a.batch)
    res = batch / "results.jsonl"
    tasks = {t["id"]: t for t in run.load_tasks(a.tasks)}
    fixtures = run.load_fixtures()
    files: dict[str, set[str] | None] = {}
    rows, missing, flagged = [], 0, 0
    for ln in res.read_text().splitlines():
        if not ln.strip():
            continue
        r = json.loads(ln)
        raw = batch / "raw" / f"{r['task_id']}__{r['arm']}__s{r['seed']}.jsonl"
        t = tasks.get(r["task_id"])
        if r.get("harness_error") or t is None or not raw.exists():
            missing += t is None
            rows.append(r)
            continue
        repo = t["repo"]
        if repo not in files:
            exp = Path(a.cache).expanduser() / "export" / f"{repo}@{fixtures[repo]['sha'][:7]}"
            files[repo] = run.repo_files(exp) if exp.exists() else None
        parsed = run.parse_stream(raw.read_text().splitlines())
        final_text = parsed.pop("final_text")
        answer, how = extract_answer(final_text)
        k = run.task_k(t)
        sc = score_items(answer or [], t["truth"]["items"], files[repo], k)
        head = sc["at_k"] if k else sc["lenient"]
        r.update(parsed)
        r.update({"class": t["class"], "tier": t.get("tier", "hard"), "answer": answer, "answer_parse": how,
                  "answer_ok": answer is not None, "metric": f"f1@{k}" if k else "set_f1", "f1": head["f1"],
                  "precision": head["precision"], "recall": head["recall"], "f1_set": sc["lenient"]["f1"],
                  "f1_strict": sc["strict"]["f1"], "score": sc,
                  "final_text_tail": final_text[-1500:] if final_text else ""})
        r.pop("mcp_warning", None)
        problem = run.mcp_problem(r["arm"], parsed)
        if problem:  # same rule as run.py: dropped from the report, re-run on resume
            r["harness_error"] = problem
            flagged += 1
        rows.append(r)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    shutil.copy2(res, res.with_name(f"results.jsonl.bak-{stamp}"))
    tmp = res.with_name("results.jsonl.tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    os.replace(tmp, res)
    print(f"re-scored {len(rows)} rows ({missing} with a task id no longer in tasks/, {flagged} newly flagged as "
          f"harness errors: MCP server not connected); backup "
          f"results.jsonl.bak-{stamp}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
