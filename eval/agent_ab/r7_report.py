#!/usr/bin/env python3
"""R7 (BEAT_SOTA A15) report: % resolved per configuration, and agent + plan (DP) against the agent alone (D).

Joins each run to swebench's report for its predictions file (r7_predictions.py names both), so every run is
resolved, unresolved, or ungraded. Ungraded stops the report: it must be graded again, never read as a pass or a fail.
- resolved: in the report's resolved_ids.
- unresolved: tests ran and failed (an ambiguous failure too), an empty patch, or a patch that does not apply (an
  error whose run_instance.log says "Patch Apply Failed": the agent's patch is broken).
- ungraded: no report; incomplete; swebench's own triage says infrastructure; or any OTHER error (no report.json for
  the instance: an image pull or container failure, as in R7-GOLD's first run, which swebench's triage missed).
As in R6, a harness error is never scored: it is listed, and the task's median is over its valid runs. DP vs D is
paired per agent and model under A17: per task the median of its k runs, then the bootstrap from 10 discordant
tasks or the exact sign test; with wall time (DP's includes the plan) and $ per run. Groups: pooled and each A16
stratum. Then DP's plan health: every DP run's plan must have opened without a staleness note and read the
history (otherwise it is a harness error); the table shows that, and what the plans held. Also writes the PROOF.md
generator's records (one per run, with ``resolved``).

    python eval/agent_ab/r7_report.py <batch dir>... --tasks "eval/agent_ab/resolve/*.yaml" --reports <dir> \
        --logs <swebench's logs/run_evaluation> --out <md>
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path
from statistics import mean, median

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stats
from proof_records import instance_ids
from r7_predictions import config, run_id

GET = {
    "resolved": lambda r: float(r["resolved"]),
    "wall": lambda r: float(r.get("wall_s") or 0.0),
    "cost": lambda r: None if r.get("cost_usd") is None else float(r["cost_usd"]),
}


def report_path(reports: Path, row: dict) -> Path:
    """swebench names a report <model_name_or_path with / as __>.<run id>; the run id is the predictions file's stem."""
    return reports / f"{config(row).replace('/', '__')}.{run_id(row)}.json"


UNGRADED = ("incomplete_ids", "infra_failure_ids")  # swebench's own triage: grade these again
APPLY_PATCH_FAIL = ">>>>> Patch Apply Failed"  # swebench.harness.constants: the agent's patch does not apply


def log_path(logs: Path, row: dict, instance: str) -> Path:
    """swebench's per-instance log: <logs>/<run id>/<model_name_or_path with / as __>/<instance>/run_instance.log."""
    return logs / run_id(row) / config(row).replace("/", "__") / instance / "run_instance.log"


def _load(path: Path) -> dict:
    if not path.exists():
        raise SystemExit(f"ungraded: no swebench report {path.name}")
    return json.loads(path.read_text())


def _ids(report: dict, key: str) -> list[str]:
    return report.get(key) or []


def _patch_failed(log: Path) -> bool:
    """swebench logged that the agent's patch does not apply (its other errors are the environment's)."""
    return log.exists() and APPLY_PATCH_FAIL in log.read_text(errors="replace")


def _ungraded(report: dict, instance: str, log: Path) -> str:
    """Why swebench did not finish grading the instance ('' when it did)."""
    if instance not in _ids(report, "submitted_ids"):
        return "not submitted"
    why = next((k for k in UNGRADED if instance in _ids(report, k)), "")
    if why or instance not in _ids(report, "error_ids") or _patch_failed(log):
        return why
    return f"an evaluation error, not a patch that fails to apply (see {log})"


def verdict(report: dict, instance: str, where: str, log: Path) -> bool:
    """Resolved or not; anything swebench did not finish grading stops the report."""
    why = _ungraded(report, instance, log)
    if why:
        raise SystemExit(f"ungraded: {instance} ({where}) is {why}: grade it again")
    return instance in _ids(report, "resolved_ids")


def grade(rows: list[dict], tasks: dict[str, dict], reports: Path, logs: Path) -> list[dict]:
    """Each valid run (no harness error) with ``resolved``."""
    valid = [r for r in rows if not r.get("harness_error")]
    loaded = {p: _load(p) for p in {report_path(reports, r) for r in valid}}
    out = []
    for r in valid:
        iid = tasks[r["task_id"]]["instance"]
        out.append({**r, "resolved": verdict(loaded[report_path(reports, r)], iid, config(r), log_path(logs, r, iid))})
    return out


def _per_config(rows: list[dict]) -> dict[str, dict]:
    by: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        by[config(r).split("#")[0]].append(r)
    return {
        c: {
            "runs": len(rs),
            "resolved": mean(r["resolved"] for r in rs),
            "wall": mean(GET["wall"](r) for r in rs),
            "cost": _known_mean(GET["cost"](r) for r in rs),
        }
        for c, rs in sorted(by.items())
    }


def _known_mean(values) -> float | None:
    known = [v for v in values if v is not None]
    return mean(known) if known else None


def _medians(rows: list[dict], cfg: str) -> dict[str, dict]:
    """{task: per-task medians} of one configuration's runs."""
    return stats.task_medians([r for r in rows if config(r).split("#")[0] == cfg], GET)


def _ratio(ours: dict[str, dict], theirs: dict[str, dict], k: str) -> float | None:
    """Our mean of k over theirs (an unknown $ on either side makes it n/a)."""
    num, den = (_known_mean(v.get(k) for v in side.values()) for side in (ours, theirs))
    return num / den if num is not None and den else None


def paired(rows: list[dict], ours: str, theirs: str) -> dict:
    """DP (ours) vs D (theirs) of one agent/model: A17's test on per-task medians of resolved, and the ratios."""
    mo, mt = _medians(rows, ours), _medians(rows, theirs)
    test = stats.paired_test({t: v["resolved"] for t, v in mo.items()}, {t: v["resolved"] for t, v in mt.items()})
    return {**test, "wall_ratio": _ratio(mo, mt, "wall"), "cost_ratio": _ratio(mo, mt, "cost")}


def record(row: dict, tasks: dict[str, dict]) -> dict:
    """The PROOF.md generator's record of one run: resolved, plus the files the patch touched."""
    tokens = row.get("tokens") or {}
    return {
        "task": tasks[row["task_id"]]["instance"],
        "arm": config(row),
        "resolved": bool(row["resolved"]),
        "top10": {"file": row.get("patch_files") or [], "func": []},
        "ms": round(1000 * GET["wall"](row)),
        "cost_usd": row.get("cost_usd"),
        "tokens": tokens.get("total"),
    }


def lines(rows: list[dict]) -> list[str]:
    """The markdown: configurations, then DP vs D per agent/model, pooled and per stratum."""
    return [
        "## R7 (BEAT_SOTA A15): % resolved, agent + `code-intel plan` (DP) vs the agent alone (D)",
        "",
        "| config | runs | resolved | wall s | $ / run |",
        "|---|---|---|---|---|",
        *(
            f"| {c} | {m['runs']} | {m['resolved']:.1%} | {m['wall']:.0f} | {_fmt(m['cost'], '.3f')} |"
            for c, m in _per_config(rows).items()
        ),
        "",
        "| group | DP vs D | tasks | delta resolved | test (discordant W/L) | p | wall ratio | $ ratio |",
        "|---|---|---|---|---|---|---|---|",
        *(_pair_line(label, group, am) for label, group in _groups(rows) for am in _agent_models(group)),
    ]


def _groups(rows: list[dict]) -> list[tuple[str, list[dict]]]:
    """pooled, then each A16 stratum the runs carry."""
    strata = sorted({s for r in rows for s in r.get("strata") or []})
    return [("pooled", rows), *((s, [r for r in rows if s in (r.get("strata") or [])]) for s in strata)]


def _agent_models(rows: list[dict]) -> list[str]:
    return sorted({config(r).rsplit("/", 1)[0] for r in rows if r["arm"] == "D"})


def _pair_line(label: str, rows: list[dict], agent_model: str) -> str:
    t = paired(rows, f"{agent_model}/DP", f"{agent_model}/D")
    return (
        f"| {label} | {agent_model} | {t['tasks']} | {t['delta']:+.3f} | {t['method']} ({t['discordant']}: "
        f"{t['wins']}/{t['losses']}) | {t['p']:.3g} | {_fmt(t['wall_ratio'])} | {_fmt(t['cost_ratio'])} |"
    )


PLAN_HEALTH_HEAD = (
    "| config | runs | plan errors | history-off notes | plan s (median) | chars (median) | fixes listed (mean) | fix ancestors (median) |"
)


def plan_health(rows: list[dict]) -> list[str]:
    """DP's plan per agent/model, harness errors included: a plan with a staleness note or no history is a plan
    error (a harness error, never scored), so both counts must be 0 for the comparison to stand (sq-plan 18:18)."""
    by: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r["arm"] == "DP":
            by[config(r).split("#")[0]].append(r)
    if not by:
        return []
    return [
        "",
        "Plan health (what each DP agent was given):",
        "",
        PLAN_HEALTH_HEAD,
        "|---|---|---|---|---|---|---|---|",
        *(_plan_line(c, rs) for c, rs in sorted(by.items())),
    ]


def _plan_line(cfg: str, rs: list[dict]) -> str:
    def known(k: str) -> list[float]:
        return [float(r[k]) for r in rs if r.get(k) is not None]

    def mid(k: str, spec: str) -> str:
        return _fmt(median(known(k)) if known(k) else None, spec)

    fixes = known("plan_fixes")
    return (
        f"| {cfg} | {len(rs)} | {sum(bool(r.get('plan_error')) for r in rs)} | "
        f"{sum(bool(r.get('plan_history_note')) for r in rs)} | {mid('plan_s', '.1f')} | {mid('plan_chars', '.0f')} | "
        f"{_fmt(mean(fixes) if fixes else None, '.1f')} | {mid('plan_fix_ancestors', '.0f')} |"
    )


def harness_errors(rows: list[dict]) -> list[str]:
    """The runs that were never scored, and why (as R6 lists them)."""
    errs = [r for r in rows if r.get("harness_error")]
    head = ["", f"Harness errors, not scored: {len(errs)} of {len(rows)} runs."] if errs else []
    return head + [f"- {r['task_id']} {config(r)}: {r['harness_error'][:200]}" for r in errs]


def _fmt(x: float | None, spec: str = ".2f") -> str:
    return "n/a" if x is None else format(x, spec)


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("batches", nargs="+", type=Path)
    ap.add_argument("--tasks", required=True)
    ap.add_argument("--reports", required=True, type=Path, help="swebench's --report_dir")
    ap.add_argument("--logs", required=True, type=Path, help="swebench's logs/run_evaluation")
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    tasks = instance_ids(a.tasks)
    rows = [json.loads(x) for b in a.batches for x in (b / "results.jsonl").read_text().splitlines() if x.strip()]
    rows = [r for r in rows if r["task_id"] in tasks]
    graded = grade(rows, tasks, a.reports, a.logs)
    a.out.write_text("\n".join([*lines(graded), *plan_health(rows), *harness_errors(rows)]) + "\n")
    a.out.with_suffix(".records.jsonl").write_text("".join(json.dumps(record(r, tasks)) + "\n" for r in graded))
    print(a.out.read_text())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
