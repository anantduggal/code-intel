"""LLM arms of the review benchmark, on the cases ``eval/review/seeded.py`` wrote.

    plain     an LLM reviews the diff alone (what a diff-only review bot sees)
    graph+llm the same LLM gets the diff, the engine's findings and the graph context per changed symbol
              (``code_intel.review.pack``); the arm's findings = the engine's + the LLM's, merged
    agent     (optional, costly) Claude Code with read-only Read/Grep/Glob in an export of the head tree and no graph

Scoring is the one ``seeded.py`` uses: a mutation is detected when a finding of severity >= warning points at the
mutated symbol or lines (an LLM finding may also name the symbol in its title); every other loud finding on a seeded
case is a false positive, and every loud finding on a clean merged commit is a false alarm.

    python -m eval.review.llm_arms --cases eval/review/results/click.json --arms plain,graph+llm \\
        --model claude-sonnet-5-5 --out eval/review/results/click-llm.json            # claude CLI, headless
    python -m eval.review.llm_arms --cases ... --backend api    # Anthropic SDK (ANTHROPIC_API_KEY, synthesis extra)
    python -m eval.review.llm_arms --cases ... --dry-run        # print one prompt per arm, call nothing

Resumable: results are appended per (case, arm) to ``<out>.jsonl`` and skipped on a re-run.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from code_intel.review.llm import GRAPH_NOTE, INSTRUCTIONS
from code_intel.review.llm import parse_findings as _parse
from eval.review.seeded import KINDS, Mutation, score

ARMS = ("plain", "graph+llm", "agent")
_SEV = {"error": 2, "warning": 1, "info": 0}


def prompt_for(case: dict[str, Any], arm: str) -> str:
    diff = case["diff"]
    if len(diff) > 60_000:
        diff = diff[:60_000] + "\n… (diff truncated)"
    parts = [INSTRUCTIONS, "", "## Diff", "```diff", diff, "```"]
    if arm == "graph+llm":
        parts[1:1] = ["", GRAPH_NOTE]
        parts += ["", "## Code graph", case.get("context") or "(no changed symbols)"]
    if arm == "agent":
        parts += ["", "The repository after the change is in the current directory; read any file you need."]
    return "\n".join(parts)


def parse_findings(text: str) -> list[dict[str, Any]]:
    return [dict(f, rule="llm", confidence=0.5, id="", source="llm") for f in _parse(text)]


def _llm_matches(f: dict[str, Any], m: Mutation) -> bool:
    """An LLM finding names its symbol loosely: match on lines near the mutation, or the mutated name."""
    name = m.symbol.rsplit(":", 2)[1].rsplit(".", 1)[-1] if m.symbol.count(":") >= 2 else m.symbol
    new = m.new_symbol.rsplit(":", 2)[1].rsplit(".", 1)[-1] if m.new_symbol.count(":") >= 2 else ""
    if f.get("path") == m.path and f.get("line") and m.start - 3 <= f["line"] <= m.end + 3:
        return True
    text = f"{f.get('symbol', '')} {f.get('title', '')}"
    return bool(re.search(rf"\b{re.escape(name)}\b", text) or (new and re.search(rf"\b{re.escape(new)}\b", text)))


def score_arm(case: dict[str, Any], findings: list[dict[str, Any]]) -> tuple[bool | None, list[dict]]:
    if case["kind"] == "clean":
        return None, [f for f in findings if _SEV[f["severity"]] >= 1]
    m = Mutation(**case["mutation"])
    loud = [f for f in findings if _SEV[f["severity"]] >= 1]
    graph_hit, _, _ = score([f for f in loud if f.get("source") != "llm"], m)
    hits = [f for f in loud if (f.get("source") == "llm" and _llm_matches(f, m))]
    fps = [f for f in loud if f.get("source") == "llm" and not _llm_matches(f, m)]
    fps += [f for f in loud if f.get("source") != "llm" and not score([f], m)[0]]
    return bool(graph_hit or hits), fps


# ── backends ─────────────────────────────────────────────────────────────────


def call_cli(prompt: str, model: str, claude_bin: str, cwd: Path | None, tools: str, timeout: int) -> dict[str, Any]:
    argv = [
        claude_bin,
        "-p",
        prompt,
        "--output-format",
        "json",
        "--model",
        model,
        "--strict-mcp-config",
        "--mcp-config",
        json.dumps({"mcpServers": {}}),
        "--tools",
        tools,
        "--permission-mode",
        "dontAsk",
        "--no-session-persistence",
        "--setting-sources",
        "project,local",
        "--max-turns",
        "30" if tools else "1",
    ]
    if tools:
        argv += ["--allowedTools", tools]
    work = cwd or Path(tempfile.mkdtemp(prefix="review-llm-"))
    t = time.perf_counter()
    # check=False: a failed model call is a scored miss for that case (its stderr is kept), not a crashed run
    proc = subprocess.run(argv, cwd=work, capture_output=True, text=True, timeout=timeout, check=False)
    secs = time.perf_counter() - t
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"text": "", "error": (proc.stderr or proc.stdout)[-500:], "seconds": secs}
    usage = data.get("usage") or {}
    return {
        "text": data.get("result", ""),
        "seconds": secs,
        "cost_usd": data.get("total_cost_usd"),
        "input_tokens": usage.get("input_tokens"),
        "output_tokens": usage.get("output_tokens"),
        "turns": data.get("num_turns"),
        "error": None if not data.get("is_error") else data.get("result"),
    }


def call_api(prompt: str, model: str, timeout: int) -> dict[str, Any]:
    from code_intel.extras import require

    sdk = require("synthesis", "anthropic")
    client = sdk.Anthropic(timeout=timeout)
    t = time.perf_counter()
    msg = client.messages.create(model=model, max_tokens=4000, messages=[{"role": "user", "content": prompt}])
    text = "".join(getattr(b, "text", "") for b in msg.content)
    return {
        "text": text,
        "seconds": time.perf_counter() - t,
        "input_tokens": msg.usage.input_tokens,
        "output_tokens": msg.usage.output_tokens,
        "error": None,
    }


def run_one(case: dict[str, Any], arm: str, args: argparse.Namespace, repo_export: Path | None) -> dict[str, Any]:
    prompt = prompt_for(case, arm)
    if args.backend == "api" and arm != "agent":
        res = call_api(prompt, args.model, args.timeout)
    else:
        tools = "Read,Grep,Glob" if arm == "agent" else ""
        res = call_cli(prompt, args.model, args.claude_bin, repo_export if arm == "agent" else None, tools, args.timeout)
    llm = parse_findings(res.get("text", ""))
    findings = llm + ([dict(f, source="graph") for f in case.get("findings", [])] if arm == "graph+llm" else [])
    detected, fps = score_arm(case, findings)
    return {
        "case": case["case"],
        "kind": case["kind"],
        "arm": arm,
        "detected": detected,
        "false_positives": fps,
        "n_llm_findings": len(llm),
        **{k: v for k, v in res.items() if k != "text"},
        "raw": res.get("text", "")[:4000],
    }


def summarize(rows: list[dict[str, Any]], cases: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    graph_rows = [{"arm": "graph", "kind": c["kind"], "detected": c["detected"], "false_positives": c["false_positives"]} for c in cases]
    for arm, rs in [("graph", graph_rows)] + [(a, [r for r in rows if r["arm"] == a]) for a in ARMS]:
        if not rs:
            continue
        seeded = [r for r in rs if r["kind"] != "clean"]
        clean = [r for r in rs if r["kind"] == "clean"]
        tp = sum(1 for r in seeded if r["detected"])
        fp = sum(len(r["false_positives"]) for r in seeded)
        out[arm] = {
            "seeded": len(seeded),
            "recall": round(tp / len(seeded), 3) if seeded else None,
            "precision": round(tp / (tp + fp), 3) if tp + fp else None,
            "by_kind": {
                k: round(sum(1 for r in seeded if r["kind"] == k and r["detected"]) / max(1, sum(1 for r in seeded if r["kind"] == k)), 3)
                for k in KINDS
            },
            "clean_commits": len(clean),
            "false_alarms_per_clean_commit": round(sum(len(r["false_positives"]) for r in clean) / len(clean), 3) if clean else None,
            "cost_usd": round(sum(r.get("cost_usd") or 0 for r in rs), 3),
        }
    return out


def render(summary: dict[str, Any]) -> str:
    rows = [
        "| arm | recall | precision | " + " | ".join(KINDS) + " | false alarms / clean commit | cost $ |",
        "|---|---:|---:|" + "---:|" * len(KINDS) + "---:|---:|",
    ]
    for arm, s in summary.items():
        rows.append(
            f"| {arm} | {s['recall']} | {s['precision']} | "
            + " | ".join(str(s["by_kind"][k]) for k in KINDS)
            + f" | {s['false_alarms_per_clean_commit']} | {s['cost_usd']} |"
        )
    return "\n".join(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.review.llm_arms", description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--cases", type=Path, required=True, help="a results file from eval/review/seeded.py")
    ap.add_argument("--arms", default="plain,graph+llm")
    ap.add_argument("--model", default="claude-sonnet-5-5")
    ap.add_argument("--backend", choices=["cli", "api"], default="cli")
    ap.add_argument("--claude-bin", default="claude")
    ap.add_argument("--repo", type=Path, help="the repository (for the agent arm's head-tree export)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--timeout", type=int, default=600)
    ap.add_argument("--limit", type=int, default=0, help="first N cases only (smoke)")
    ap.add_argument("--out", type=Path)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    data = json.loads(args.cases.read_text())
    cases = data["cases"][: args.limit or None]
    arms = [a.strip() for a in args.arms.split(",") if a.strip()]
    if args.dry_run:
        for arm in arms:
            print(f"===== {arm} =====\n{prompt_for(cases[0], arm)[:6000]}\n")
        return 0
    if "agent" in arms and args.repo is None:
        ap.error("--repo is needed for the agent arm")
    out_jsonl = (args.out or args.cases.with_suffix(".llm.json")).with_suffix(".jsonl")
    done = set()
    rows: list[dict[str, Any]] = []
    if out_jsonl.exists():
        for line in out_jsonl.read_text().splitlines():
            r = json.loads(line)
            rows.append(r)
            done.add((r["case"], r["arm"]))
    todo = [(c, a) for c in cases for a in arms if (c["case"], a) not in done]
    print(f"{len(todo)} runs ({len(done)} done) · model {args.model} · backend {args.backend}", flush=True)
    export = None
    if "agent" in arms:
        export = Path(tempfile.mkdtemp(prefix="review-agent-"))
        subprocess.run(f"git -C {args.repo} archive {data['commit']} | tar -x -C {export}", shell=True, check=True)
    with cf.ThreadPoolExecutor(max_workers=args.workers) as pool, out_jsonl.open("a") as fh:
        futs = {pool.submit(run_one, c, a, args, export): (c["case"], a) for c, a in todo}
        for fut in cf.as_completed(futs):
            try:
                r = fut.result()
            except Exception as exc:  # noqa: BLE001
                print(f"  {futs[fut]} failed: {exc}", flush=True)
                continue
            rows.append(r)
            fh.write(json.dumps(r) + "\n")
            fh.flush()
            print(
                f"  {r['arm']:10} {r['kind']:11} {'HIT ' if r['detected'] else ('MISS' if r['detected'] is False else 'CLEAN')} "
                f"fp={len(r['false_positives'])} {r.get('seconds', 0):.0f}s {r['case'][:50]}",
                flush=True,
            )
    summary = summarize(rows, cases)
    print(render(summary))
    if args.out:
        args.out.write_text(json.dumps({"label": data.get("label"), "model": args.model, "summary": summary}, indent=1))
    return 0


if __name__ == "__main__":
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    sys.exit(main())
