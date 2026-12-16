#!/usr/bin/env python3
"""Report for an agent A/B batch: per-arm table, paired deltas vs arm A with bootstrap 95% CIs over tasks, and a
per-class breakdown.

    python eval/agent_ab/report.py <batch dir or results.jsonl> [more ...] [--out report.md] [--json report.json]

Pairing: each metric is first averaged over seeds per (task, arm). A delta X-A is then the per-task difference,
over the tasks both arms ran; its CI is a percentile bootstrap that resamples tasks (10,000 draws, fixed seed).
Runs with a harness error are dropped; runs that ended without a parseable answer score F1 = 0 and are counted
in "no answer".
"""

from __future__ import annotations

import argparse
import json
import random
from collections import defaultdict
from pathlib import Path
from statistics import mean

METRICS = [
    # key, label, getter, format
    ("f1", "F1 (impact: F1@k)", lambda r: r.get("f1") or 0.0, "{:.3f}"),
    ("f1_set", "set-F1", lambda r: r.get("f1_set", r.get("f1")) or 0.0, "{:.3f}"),
    ("precision", "precision", lambda r: r.get("precision") or 0.0, "{:.3f}"),
    ("recall", "recall", lambda r: r.get("recall") or 0.0, "{:.3f}"),
    ("tok_in", "tokens in", lambda r: (r.get("tokens") or {}).get("total_in", 0), "{:,.0f}"),
    ("tok_out", "tokens out", lambda r: (r.get("tokens") or {}).get("output", 0), "{:,.0f}"),
    ("cost", "cost $", lambda r: r.get("cost_usd") or 0.0, "{:.3f}"),
    ("first_in", "turn-1 tokens in", lambda r: r.get("first_turn_in") or 0, "{:,.0f}"),
    ("requests", "model requests", lambda r: r.get("n_requests") or 0, "{:.1f}"),
    ("turns", "turns", lambda r: r.get("num_turns") or 0, "{:.1f}"),
    ("tools", "tool calls", lambda r: r.get("n_tool_calls") or 0, "{:.1f}"),
    ("wall", "wall s", lambda r: r.get("wall_s") or 0.0, "{:.0f}"),
]
DELTA_KEYS = ["f1", "recall", "precision", "tok_in", "first_in", "tok_out", "cost", "turns", "wall"]
BOOT = 10_000


def load(paths: list[str]) -> list[dict]:
    rows = []
    for p in paths:
        f = Path(p)
        if f.is_dir():
            f = f / "results.jsonl"
        for ln in f.read_text().splitlines():
            if ln.strip():
                rows.append(json.loads(ln))
    # last write wins for a (task, arm, seed, model, ci_version)
    dedup = {}
    for r in rows:
        dedup[(r["task_id"], r["arm"], r["seed"], r.get("model"), r.get("ci_version"))] = r
    return list(dedup.values())


def per_task(rows: list[dict], key: str) -> dict[str, dict[str, float]]:
    """{arm: {task: mean over seeds}}"""
    get = next(m[2] for m in METRICS if m[0] == key)
    acc: dict[str, dict[str, list[float]]] = defaultdict(lambda: defaultdict(list))
    for r in rows:
        acc[r["arm"]][r["task_id"]].append(float(get(r)))
    return {a: {t: mean(v) for t, v in d.items()} for a, d in acc.items()}


def boot_ci(diffs: list[float], seed: int = 7) -> tuple[float, float]:
    if len(diffs) < 2:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(BOOT))
    return means[int(0.025 * BOOT)], means[int(0.975 * BOOT) - 1]


def fmt(v: float, f: str) -> str:
    if v != v:  # nan
        return "n/a"
    return f.format(v)


def build(rows: list[dict]) -> tuple[str, dict]:
    ok = [r for r in rows if not r.get("harness_error")]
    errs = [r for r in rows if r.get("harness_error")]
    arms = sorted({r["arm"] for r in ok}, key=lambda a: "ABCPSG".find(a) if a in "ABCPSG" else 9)
    models = sorted({r.get("model") for r in ok})
    civ = sorted({r.get("ci_version") for r in ok})
    tasks = sorted({r["task_id"] for r in ok})
    out: dict = {"models": models, "ci_versions": civ, "n_tasks": len(tasks), "arms": {}, "deltas": {},
                 "classes": {}}
    lines = ["# Agent A/B report", "",
             f"- model: {', '.join(map(str, models))}; code-intel: {', '.join(map(str, civ))}",
             f"- {len(tasks)} tasks, {len(ok)} runs ({len(errs)} harness errors dropped)", ""]

    # ---- per-arm table
    hdr = ["arm", "runs", "no answer"] + [m[1] for m in METRICS] + ["adoption %", "ci calls/run"]
    lines += ["## Per arm (mean per run)", "", "| " + " | ".join(hdr) + " |", "|" + "---|" * len(hdr)]
    for a in arms:
        rs = [r for r in ok if r["arm"] == a]
        noans = sum(1 for r in rs if not r.get("answer_ok"))
        vals = {m[0]: mean(float(m[2](r)) for r in rs) for m in METRICS}
        adopt = (100.0 * mean(1.0 if r.get("used_ci") else 0.0 for r in rs)) if a != "A" else float("nan")
        cicalls = mean(float(r.get("n_ci_calls") or 0) for r in rs) if a != "A" else float("nan")
        out["arms"][a] = {"runs": len(rs), "no_answer": noans, **vals, "adoption_pct": adopt, "ci_calls": cicalls}
        cells = [a, str(len(rs)), str(noans)] + [fmt(vals[m[0]], m[3]) for m in METRICS] + \
                [fmt(adopt, "{:.0f}"), fmt(cicalls, "{:.1f}")]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")

    # ---- paired deltas vs A
    if "A" in arms and len(arms) > 1:
        lines += ["## Paired deltas vs arm A (mean over tasks, bootstrap 95% CI over tasks)", "",
                  "| delta | tasks | " + " | ".join(next(m[1] for m in METRICS if m[0] == k) for k in DELTA_KEYS)
                  + " |", "|" + "---|" * (len(DELTA_KEYS) + 2)]
        for a in arms:
            if a == "A":
                continue
            cells = [f"{a}-A"]
            out["deltas"][f"{a}-A"] = {}
            n_common = None
            for k in DELTA_KEYS:
                pt = per_task(ok, k)
                common = sorted(set(pt.get("A", {})) & set(pt.get(a, {})))
                n_common = len(common)
                diffs = [pt[a][t] - pt["A"][t] for t in common]
                d = mean(diffs) if diffs else float("nan")
                lo, hi = boot_ci(diffs)
                base = mean(pt["A"][t] for t in common) if common else float("nan")
                rel = (d / base * 100) if base and base == base and k not in ("f1", "recall", "precision") else None
                out["deltas"][f"{a}-A"][k] = {"mean": d, "ci95": [lo, hi], "n": len(common), "rel_pct": rel}
                f = next(m[3] for m in METRICS if m[0] == k)
                cell = f"{fmt(d, f)} [{fmt(lo, f)}, {fmt(hi, f)}]"
                if rel is not None:
                    cell += f" ({rel:+.0f}%)"
                cells.append(cell)
            cells.insert(1, str(n_common))
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")
        # paired win/tie/loss on F1
        pt = per_task(ok, "f1")
        wl = []
        for a in arms:
            if a == "A":
                continue
            common = set(pt.get("A", {})) & set(pt.get(a, {}))
            w = sum(1 for t in common if pt[a][t] > pt["A"][t] + 1e-9)
            lo_ = sum(1 for t in common if pt[a][t] < pt["A"][t] - 1e-9)
            wl.append(f"{a} vs A on F1: {w} better / {len(common) - w - lo_} tied / {lo_} worse")
            out["deltas"][f"{a}-A"]["f1_wtl"] = [w, len(common) - w - lo_, lo_]
        lines += ["- " + x for x in wl] + [""]

    # ---- setup effect: arm S (`code-intel setup` applied: rules block in CLAUDE.md) against plain MCP (B) and the
    # system-prompt steering note (C). The turn-1 delta S-B is the rules block itself: ~0 means CLAUDE.md was not
    # loaded, so the S runs did not test the setup.
    if "S" in arms and any(r in arms for r in ("B", "C")):
        lines += ["## Setup effect: arm S vs B and C (paired by task, bootstrap 95% CI)", "",
                  "| delta | tasks | adoption pts | " + " | ".join(next(m[1] for m in METRICS if m[0] == k)
                                                       for k in DELTA_KEYS) + " |",
                  "|" + "---|" * (len(DELTA_KEYS) + 3)]
        out["setup"] = {}
        adopt = {a: {} for a in arms}
        for r in ok:
            adopt[r["arm"]].setdefault(r["task_id"], []).append(1.0 if r.get("used_ci") else 0.0)
        adopt = {a: {t: mean(v) * 100 for t, v in d.items()} for a, d in adopt.items()}
        for ref in ("B", "C"):
            if ref not in arms:
                continue
            key = f"S-{ref}"
            out["setup"][key] = {}
            common_a = sorted(set(adopt["S"]) & set(adopt[ref]))
            ad = [adopt["S"][t] - adopt[ref][t] for t in common_a]
            lo, hi = boot_ci(ad)
            cells = [key, str(len(common_a)), f"{fmt(mean(ad) if ad else float('nan'), '{:+.0f}')} "
                                              f"[{fmt(lo, '{:+.0f}')}, {fmt(hi, '{:+.0f}')}]"]
            out["setup"][key]["adoption_pts"] = {"mean": mean(ad) if ad else float("nan"), "ci95": [lo, hi]}
            for k in DELTA_KEYS:
                pt = per_task(ok, k)
                common = sorted(set(pt.get("S", {})) & set(pt.get(ref, {})))
                diffs = [pt["S"][t] - pt[ref][t] for t in common]
                d = mean(diffs) if diffs else float("nan")
                lo, hi = boot_ci(diffs)
                out["setup"][key][k] = {"mean": d, "ci95": [lo, hi], "n": len(common)}
                f = next(m[3] for m in METRICS if m[0] == k)
                cells.append(f"{fmt(d, f)} [{fmt(lo, f)}, {fmt(hi, f)}]")
            lines.append("| " + " | ".join(cells) + " |")
        if "B" in arms:
            f_in = per_task(ok, "first_in")
            common = sorted(set(f_in.get("S", {})) & set(f_in.get("B", {})))
            if common:
                block_tok = mean(f_in["S"][t] - f_in["B"][t] for t in common)
                out["setup"]["rules_block_turn1_tokens"] = block_tok
                lines += ["", f"- Rules block in context: turn-1 prompt S − B = {block_tok:+,.0f} tokens over "
                              f"{len(common)} tasks"
                              + (" (≈ 0: CLAUDE.md was NOT loaded, so these S runs do not test the setup)"
                                 if abs(block_tok) < 100 else ".")]
        lines.append("")

    # ---- grep hook (arm G): the graph reaches the agent only as annotations on its own Grep results. Its effect on
    # F1 / tokens / turns is the G row of the deltas-vs-A table; here: did the hook fire, how fast, how much it added.
    g_rows = [r for r in ok if r["arm"] == "G"]
    if g_rows:
        greps = sum((r.get("tool_calls") or {}).get("Grep", 0) for r in g_rows)
        calls = sum(int(r.get("hook_calls") or 0) for r in g_rows)
        annotated = sum(int(r.get("hook_annotated") or 0) for r in g_rows)
        chars = [int(r.get("hook_chars") or 0) for r in g_rows]
        p50s = sorted(r["hook_ms_p50"] for r in g_rows if r.get("hook_ms_p50") is not None)
        mx = max((r["hook_ms_max"] for r in g_rows if r.get("hook_ms_max") is not None), default=float("nan"))
        fails = sum(int(r.get("hook_failures") or 0) + int(r.get("hook_errors") or 0) for r in g_rows)
        out["grep_hook"] = {"runs": len(g_rows), "grep_calls": greps, "hook_calls": calls, "annotated": annotated,
                            "chars_per_run_mean": mean(chars), "hook_ms_p50_median": p50s[len(p50s) // 2] if p50s else None,
                            "hook_ms_max": mx, "failures": fails}
        lines += ["## Grep hook (arm G = A + `code-intel setup --grep-hook`)", "",
                  (f"- Fired on {calls} of {greps} Grep calls over {len(g_rows)} runs; {annotated} annotations added "
                   f"({annotated / calls * 100 if calls else 0:.0f}% of calls); failures {fails}."),
                  (f"- Added context: {mean(chars):,.0f} chars per run on average (≈ {mean(chars) / 4:,.0f} tokens, "
                   "carried by every later request of the run)."),
                  (f"- Hook work in-process: median of per-run p50 "
                   f"{(p50s[len(p50s) // 2] if p50s else float('nan')):.1f} ms, max {mx:.1f} ms (interpreter start "
                   "comes on top; see eval/agent_ab/grep_hook_bench.py)."),
                  "- Answer quality, tokens and turns: the G row of the deltas-vs-A table above.", ""]

    # ---- tool-definition overhead: the turn-1 prompt grows by the MCP tool definitions + server instructions;
    # every later request re-sends them, so the overhead of a run is about (turn-1 delta) x (model requests)
    if "A" in arms and len(arms) > 1:
        f_in = per_task(ok, "first_in")
        reqs = per_task(ok, "requests")
        tin = per_task(ok, "tok_in")
        lines += ["## Tool-definition overhead vs arm A (turn-1 prompt size, paired by task)", "",
                  "| arm | turn-1 tokens in | overhead per request | est. overhead per run | share of tokens in | "
                  "tokens in net of overhead | net delta vs A |", "|---|---|---|---|---|---|---|"]
        out["overhead"] = {}
        for a in arms:
            common = sorted(set(f_in.get("A", {})) & set(f_in.get(a, {})))
            if not common:
                continue
            per_req = mean(f_in[a][t] - f_in["A"][t] for t in common)
            per_run = mean((f_in[a][t] - f_in["A"][t]) * reqs[a][t] for t in common)
            share = per_run / mean(tin[a][t] for t in common) * 100 if a != "A" else 0.0
            net = [tin[a][t] - (f_in[a][t] - f_in["A"][t]) * reqs[a][t] for t in common]
            net_d = [n - tin["A"][t] for n, t in zip(net, common)]
            lo, hi = boot_ci(net_d)
            out["overhead"][a] = {"first_in": mean(f_in[a][t] for t in common), "per_request": per_req,
                                  "per_run": per_run, "share_pct": share, "net_tok_in": mean(net),
                                  "net_delta": mean(net_d), "net_delta_ci95": [lo, hi]}
            lines.append(f"| {a} | {mean(f_in[a][t] for t in common):,.0f} | {per_req:+,.0f} | {per_run:+,.0f} | "
                         f"{share:.0f}% | {mean(net):,.0f} | "
                         + ("-" if a == "A" else f"{mean(net_d):+,.0f} [{fmt(lo, '{:+,.0f}')}, {fmt(hi, '{:+,.0f}')}]")
                         + " |")
        lines.append("")

    # ---- per tier (easy = ceiling controls, hard = the tasks the delta is about)
    tiers = sorted({r.get("tier", "hard") for r in ok})
    if len(tiers) > 1:
        lines += ["## Per tier (mean F1 | mean tokens in)", "", "| tier | tasks | " + " | ".join(arms) + " | " +
                  " | ".join(f"F1 {a}-A" for a in arms if a != "A") + " |",
                  "|" + "---|" * (2 + len(arms) + len([a for a in arms if a != "A"]))]
        for tr in tiers:
            rt = [r for r in ok if r.get("tier", "hard") == tr]
            cells = [tr, str(len({r["task_id"] for r in rt}))]
            for a in arms:
                ra = [r for r in rt if r["arm"] == a]
                cells.append(f"{mean(r.get('f1') or 0.0 for r in ra):.2f} \\| "
                             f"{mean((r.get('tokens') or {}).get('total_in', 0) for r in ra)/1000:.0f}k" if ra else "-")
            pt_f1 = per_task(rt, "f1")
            for a in arms:
                if a == "A":
                    continue
                common = sorted(set(pt_f1.get("A", {})) & set(pt_f1.get(a, {})))
                diffs = [pt_f1[a][t] - pt_f1["A"][t] for t in common]
                lo, hi = boot_ci(diffs)
                cells.append(f"{mean(diffs):+.2f} [{fmt(lo, '{:+.2f}')}, {fmt(hi, '{:+.2f}')}]" if diffs else "-")
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")

    # ---- per class
    classes = sorted({r["class"] for r in ok})
    lines += ["## Per class (mean F1 | mean tokens in | adoption %)", "",
              "| class | tasks | " + " | ".join(arms) + " | " +
              " | ".join(f"F1 {a}-A" for a in arms if a != "A") + " |",
              "|" + "---|" * (2 + len(arms) + len([a for a in arms if a != "A"]))]
    for c in classes:
        rc = [r for r in ok if r["class"] == c]
        ntask = len({r["task_id"] for r in rc})
        cells = [c, str(ntask)]
        out["classes"][c] = {"tasks": ntask}
        for a in arms:
            ra = [r for r in rc if r["arm"] == a]
            if not ra:
                cells.append("-")
                continue
            f1 = mean(r.get("f1") or 0.0 for r in ra)
            tok = mean((r.get("tokens") or {}).get("total_in", 0) for r in ra)
            ad = 100.0 * mean(1.0 if r.get("used_ci") else 0.0 for r in ra)
            cells.append(f"{f1:.2f} \\| {tok/1000:.0f}k" + (f" \\| {ad:.0f}%" if a != "A" else ""))
            out["classes"][c][a] = {"f1": f1, "tok_in": tok, "adoption_pct": ad}
        pt_f1 = per_task(rc, "f1")
        for a in arms:
            if a == "A":
                continue
            common = sorted(set(pt_f1.get("A", {})) & set(pt_f1.get(a, {})))
            diffs = [pt_f1[a][t] - pt_f1["A"][t] for t in common]
            if diffs:
                lo, hi = boot_ci(diffs)
                cells.append(f"{mean(diffs):+.2f} [{fmt(lo, '{:+.2f}')}, {fmt(hi, '{:+.2f}')}]")
            else:
                cells.append("-")
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")

    # ---- code-intel tool use
    tool_use: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in ok:
        for name in r.get("ci_sequence") or []:
            tool_use[r["arm"]][name] += 1
    if tool_use:
        lines += ["## code-intel tool calls by name", ""]
        for a in arms:
            if a in tool_use:
                lines.append(f"- {a}: " + ", ".join(f"{k} {v}" for k, v in sorted(tool_use[a].items(),
                                                                                 key=lambda kv: -kv[1])))
        lines.append("")
    out["tool_use"] = {a: dict(v) for a, v in tool_use.items()}

    # ---- per task
    lines += ["## Per task (F1 mean over seeds; tokens in, k)", "",
              "| task | class | " + " | ".join(arms) + " |", "|" + "---|" * (2 + len(arms))]
    f1t, tokt = per_task(ok, "f1"), per_task(ok, "tok_in")
    cls = {r["task_id"]: r["class"] for r in ok}
    for t in tasks:
        cells = [t, cls[t]]
        for a in arms:
            if t in f1t.get(a, {}):
                cells.append(f"{f1t[a][t]:.2f} ({tokt[a][t]/1000:.0f}k)")
            else:
                cells.append("-")
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")

    warn = [r for r in ok if r.get("mcp_warning")]
    if warn or errs:
        lines += ["## Problems", ""]
        for r in warn:
            lines.append(f"- {r['task_id']} {r['arm']} s{r['seed']}: {r['mcp_warning']}")
        for r in errs:
            lines.append(f"- {r['task_id']} {r['arm']} s{r['seed']}: harness error {r['harness_error'][:200]}")
        lines.append("")
    return "\n".join(lines), out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+")
    ap.add_argument("--out", default=None, help="write markdown here (default: <first batch dir>/report.md)")
    ap.add_argument("--json", default=None)
    a = ap.parse_args()
    rows = load(a.inputs)
    md, data = build(rows)
    first = Path(a.inputs[0])
    base = first if first.is_dir() else first.parent
    out = Path(a.out) if a.out else base / "report.md"
    out.write_text(md)
    Path(a.json or out.with_suffix(".json")).write_text(json.dumps(data, indent=1, default=str))
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
