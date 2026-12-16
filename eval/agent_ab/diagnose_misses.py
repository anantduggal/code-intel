#!/usr/bin/env python3
"""Why did a run miss? For each scored run below 1.0, compare three sets:
- the gold items;
- the agent's answer (only the first k count at F1@k);
- the symbols in the code-intel replies the agent got (every mcp__codeintel__* result in its transcript, parsed to
  path:Qual against the subject's AST; the AST index is shared with eval/tool_golden).

FN and FP are the grader's own lists for the run (F1@k when the task is ranked), so the causes add up to the score.
Each missed gold item (FN) and each extra answer item (FP) gets one cause:

| cause | meaning |
|---|---|
| graph: nested def -> outer | the tool reported the def that encloses a nested gold def (calls credited to the outer function); the FP side of the same pair is labelled the same |
| graph: missing | the gold item is in no code-intel reply |
| agent: missed (no code-intel call) | the run made no code-intel call, so the graph cannot be blamed |
| graph: extra | the extra item came from a code-intel reply |
| agent: dropped | a code-intel reply had the gold item, the answer does not |
| agent: added | the extra item is in no code-intel reply (the agent found or guessed it) |
| rank: beyond k | the gold item is in the answer but after position k |

A run is "agent stopped early" when every scored answer item came from code-intel replies, at least one gold item
was missing from them, and the agent made no Grep / Read call after its last code-intel call.

    python eval/agent_ab/diagnose_misses.py --runs runs/full2-ts --cache cache --arms S --class impact [--md out.md]
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tool_golden"))
import run  # noqa: E402
from goldlib import RepoIndex, parse_items  # noqa: E402  # pyright: ignore[reportMissingImports]  # tool_golden, on sys.path
from score import parse_item  # noqa: E402


def transcript_calls(path: Path) -> list[dict]:
    """[{tool, input, text, after}] in order; ``after`` = names of the tools called after this one."""
    calls, by_id, order = [], {}, []
    for ln in path.read_text(errors="replace").splitlines():
        try:
            e = json.loads(ln)
        except json.JSONDecodeError:
            continue
        msg = e.get("message") if isinstance(e, dict) else None
        if not isinstance(msg, dict):
            continue
        for c in msg.get("content") or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "tool_use":
                rec = {"tool": c.get("name", ""), "input": c.get("input") or {}, "text": ""}
                by_id[c.get("id")] = rec
                calls.append(rec)
                order.append(rec["tool"])
            elif c.get("type") == "tool_result" and c.get("tool_use_id") in by_id:
                t = c.get("content")
                if isinstance(t, list):
                    t = "\n".join(x.get("text", "") for x in t if isinstance(x, dict))
                t = t or ""
                if t.startswith("{"):  # a tool with an outputSchema reaches the agent as {"result": "<markdown>"}
                    try:
                        j = json.loads(t)
                        if isinstance(j, dict) and isinstance(j.get("result"), str):
                            t = j["result"]
                            by_id[c["tool_use_id"]]["json_wrapped"] = True
                    except json.JSONDecodeError:
                        pass
                by_id[c["tool_use_id"]]["text"] = t
    for i, rec in enumerate(calls):
        rec["after"] = order[i + 1 :]
    return calls


def _same(a: str, b: str) -> bool:
    """The lenient grader's match: same file, and the qualified names equal or one a dotted suffix of the other."""
    (pa, qa), (pb, qb) = a.split(":", 1), b.split(":", 1)
    return pa == pb and (qa == qb or qa.endswith("." + qb) or qb.endswith("." + qa))


def diagnose(row: dict, task: dict, idx: RepoIndex, files: set[str], raw: Path) -> dict:
    k = run.task_k(task)
    # FN and FP are the grader's own lists (at_k when the task is ranked, else lenient), so the diagnosis can never
    # disagree with the score: the lenient grader accepts `path:method` for `path:Class.method`, and a strict
    # re-match here would report misses that cost nothing (init-genai-client s1: 2 of 3 "misses" were that)
    sc = row.get("score") or {}
    graded = (sc.get("at_k") if k and sc.get("at_k") else sc.get("lenient")) or {}  # same value: at_k is truthy
    missed, extra = list(graded.get("missed") or []), list(graded.get("false_pos") or [])
    answer = []
    for x in row.get("answer") or []:
        it = parse_item(x, files)
        if it and it.key() not in answer:
            answer.append(it.key())
    calls = transcript_calls(raw)
    ci = [c for c in calls if c["tool"].startswith(run.MCP_PREFIX)]
    tool_items: set[str] = set()
    for c in ci:
        items, _ = parse_items(c["text"], idx)
        tool_items |= set(items)

    def outer_of(item: str) -> str | None:
        """The innermost enclosing Function/Method of a nested def that a code-intel reply named instead of it."""
        rel, qual = item.split(":", 1)
        outer = [f"{rel}:{'.'.join(qual.split('.')[:i])}" for i in range(1, qual.count(".") + 1)]
        hits = [o for o in outer if o in tool_items and o in idx.by_item and idx.by_item[o].kind in ("Function", "Method")]
        return hits[-1] if hits else None

    fn, fp, outers = [], [], {}
    for t in missed:
        if any(_same(t, a) for a in answer):
            fn.append((t, "rank: beyond k"))
        elif not ci:
            fn.append((t, "agent: missed (no code-intel call)"))
        elif any(_same(t, x) for x in tool_items):
            fn.append((t, "agent: dropped"))
        elif (o := outer_of(t)) is not None:
            outers[o] = t
            fn.append((t, f"graph: nested def -> outer ({o.split(':', 1)[1]})"))
        else:
            fn.append((t, "graph: missing"))
    for a in extra:
        if a in outers:  # the same mistake seen from the answer's side: the outer def in place of the nested one
            fp.append((a, f"graph: nested def -> outer (for {outers[a].split(':', 1)[1]})"))
        elif any(_same(a, x) for x in tool_items):
            fp.append((a, "graph: extra"))
        else:
            fp.append((a, "agent: added"))
    last_ci = max((i for i, c in enumerate(calls) if c["tool"].startswith(run.MCP_PREFIX)), default=None)
    checked_after = last_ci is not None and any(t in ("Grep", "Read", "Bash", "Glob") for t in calls[last_ci]["after"])
    # "stopped early": the answer is exactly what code-intel said, code-intel lacked a gold item, and the agent never
    # checked it with grep/read; a run that verified and still missed is an agent miss, not over-trust
    stopped = (
        bool(ci)
        and all(any(_same(a, x) for x in tool_items) for a in (answer[:k] if k else answer))
        and any(c == "graph: missing" or c.startswith("graph: nested") for _, c in fn)
        and not checked_after
    )
    return {
        "task": row["task_id"],
        "arm": row["arm"],
        "seed": row["seed"],
        "f1": row["f1"],
        "k": k,
        "turns": row.get("num_turns"),
        "ci_calls": [f"{c['tool'][len(run.MCP_PREFIX) :]}({json.dumps(c['input'])[:80]})" for c in ci],
        "n_truth": (sc.get("n_truth")),
        "n_answer": len(answer),
        "n_tool_items": len(tool_items),
        "fn": fn,
        "fp": fp,
        "stopped_early": stopped,
        "checked_after_ci": checked_after,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--runs", required=True)
    ap.add_argument("--cache", required=True)
    ap.add_argument("--arms", default="S")
    ap.add_argument("--class", dest="cls", default="impact")
    ap.add_argument("--tasks", default=str(HERE / "tasks" / "*.yaml"))
    ap.add_argument("--max-f1", type=float, default=0.999)
    ap.add_argument("--md", default=None)
    a = ap.parse_args()
    tasks = {t["id"]: t for t in run.load_tasks([a.tasks])}
    fixtures = run.load_fixtures(None)
    rows = [json.loads(x) for x in (Path(a.runs) / "results.jsonl").read_text().splitlines() if x.strip()]
    rows = [
        r
        for r in rows
        if not r.get("harness_error")
        and r["arm"] in a.arms.split(",")
        and r["class"] == a.cls
        and r["f1"] <= a.max_f1
        and r["task_id"] in tasks
    ]
    idxs, files = {}, {}
    out = []
    for r in sorted(rows, key=lambda r: (r["task_id"], r["arm"], r["seed"])):
        repo = r["repo"]
        if repo not in idxs:
            exp = Path(a.cache) / "export" / f"{repo}@{fixtures[repo]['sha'][:7]}"
            idxs[repo], files[repo] = RepoIndex(exp), run.repo_files(exp)
        raw = Path(a.runs) / "raw" / f"{r['task_id']}__{r['arm']}__s{r['seed']}.jsonl"
        out.append(diagnose(r, tasks[r["task_id"]], idxs[repo], files[repo], raw))
    causes = Counter(c.split(" (")[0] for d in out for _, c in d["fn"] + d["fp"])  # by cause, not per symbol
    lines = [
        f"# Misses: {a.runs} arms {a.arms}, class {a.cls}, F1 ≤ {a.max_f1}: {len(out)} runs",
        "",
        "| task | arm s | F1 | turns | code-intel calls | FN (cause) | FP (cause) | stopped early |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for d in out:
        fn = "; ".join(f"{t.split(':', 1)[1]} ({c})" for t, c in d["fn"]) or "-"
        fp = "; ".join(f"{t.split(':', 1)[1]} ({c})" for t, c in d["fp"]) or "-"
        lines.append(
            f"| {d['task']} | {d['arm']} s{d['seed']} | {d['f1']:.2f} | {d['turns']} | "
            f"{', '.join(d['ci_calls']) or '-'} | {fn} | {fp} | {'yes' if d['stopped_early'] else 'no'} |"
        )
    lines += ["", "Causes over all FN + FP items:", ""] + [f"- {c}: {n}" for c, n in causes.most_common()]
    md = "\n".join(lines) + "\n"
    if a.md:
        Path(a.md).write_text(md)
        Path(a.md).with_suffix(".json").write_text(json.dumps(out, indent=1))
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
