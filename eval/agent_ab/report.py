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
import glob
import json
import math
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from statistics import mean

import stats  # A17's paired tests (eval/agent_ab, on sys.path as the script's own folder)
import yaml
from codex_agent import cost_from_tokens

METRICS = [
    # key, label, getter, format
    # None = not applicable (a loc task with no gold function): left out of means and pairs, never read as a miss
    ("f1", "F1 (impact: F1@k; loc: func@10)", lambda r: r.get("f1"), "{:.3f}"),
    ("f1_set", "set-F1", lambda r: r.get("f1_set", r.get("f1")), "{:.3f}"),
    ("precision", "precision", lambda r: r.get("precision"), "{:.3f}"),
    ("recall", "recall", lambda r: r.get("recall"), "{:.3f}"),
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


# gold functions per task: under the capped @k rule, func@5 asks "is the gold in the first 5" of a 1-gold task and
# "are the first 5 all gold" of a 5+-gold task, so the R6 report shows each size apart, DESCRIPTIVE only (the
# orchestrator's decision on ci-lang-jvm's finding, 15:5x: A17 is pre-registered, verdicts stay pooled func@5/file@5)
GOLD_SIZES = (("1", 1, 1), ("2-4", 2, 4), (">=5", 5, float("inf")))


def gold_size(n: int) -> str | None:
    return next((label for label, lo, hi in GOLD_SIZES if lo <= n <= hi), None)


def retag(rows: list[dict], task_glob: str) -> list[dict]:
    """Rows take their task's current language, strata and gold size by task id. Tags can land after a batch ran
    (A16's strata for the non-Python A11 tasks did); the tasks' prompts and gold are unchanged, so the runs stand."""
    tags = {}
    for f in sorted(glob.glob(task_glob)):
        t = yaml.safe_load(Path(f).read_text())
        gold = len((t.get("truth") or {}).get("items") or [])
        tags[t["id"]] = {"language": t.get("language"), "strata": t.get("strata") or [], "gold_size": gold_size(gold)}
    return [{**r, **tags.get(r["task_id"], {})} for r in rows]


PRICES = Path(__file__).resolve().parent / "prices.yaml"


def reprice(rows: list[dict], prices: Path = PRICES) -> list[dict]:
    """A Codex run recorded before its model had a sourced price gets one from its tokens (codex_agent's own formula),
    marked ``cost_repriced``; Claude Code reports its own cost, and a model still without a price stays n/a."""
    table = (yaml.safe_load(prices.read_text()) or {}).get("models") or {}
    return [
        {**r, "cost_usd": cost_from_tokens(r["tokens"], table[r["model"]]), "cost_repriced": True}
        if r.get("agent") == "codex" and r.get("cost_usd") is None and r.get("model") in table and r.get("tokens")
        else r
        for r in rows
    ]


def load(paths: list[str]) -> list[dict]:
    rows = []
    for p in paths:
        f = Path(p)
        if f.is_dir():
            f = f / "results.jsonl"
        for ln in f.read_text().splitlines():
            if ln.strip():
                rows.append(json.loads(ln))
    # last write wins for a (task, arm, seed, agent, model, ci_version)
    dedup = {}
    for r in rows:
        dedup[(r["task_id"], r["arm"], r["seed"], r.get("agent", "claude"), r.get("model"), r.get("ci_version"))] = r
    return list(dedup.values())


def per_task(rows: list[dict], key: str) -> dict[str, dict[str, float]]:
    """{arm: {task: mean over seeds}}, over the runs where the measure applies"""
    get = next(m[2] for m in METRICS if m[0] == key)
    return {a: {t: cols[key] for t, cols in _task_means(rs, {key: get}).items()} for a, rs in _by_arm(rows).items()}


def known_mean(values: Iterable[float | None]) -> float:
    """The mean of the values that apply (None: not applicable), NaN when none does. An unknown cost is NaN, not
    None, so it still spoils its mean."""
    known = [v for v in values if v is not None]
    return mean(known) if known else float("nan")


def _by_arm(rows: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        groups[r["arm"]].append(r)
    return groups


def _task_means(rows: list[dict], getters: dict) -> dict[str, dict[str, float]]:
    """{task: {measure: mean over seeds}}; a measure that applies to none of a task's runs is absent."""
    acc: dict = defaultdict(lambda: defaultdict(list))
    for r in rows:
        for k, get in getters.items():
            v = get(r)
            if v is not None:
                acc[r["task_id"]][k].append(float(v))
    return {t: {k: mean(v) for k, v in ms.items()} for t, ms in acc.items()}


def _pair_diffs(ours: dict[str, dict[str, float]], base: dict[str, dict[str, float]], k: str) -> list[float]:
    """ours - base on measure k, over the tasks where both have it."""
    return [ours[t][k] - base[t][k] for t in sorted(set(ours) & set(base)) if k in ours[t] and k in base[t]]


def boot_ci(diffs: list[float], seed: int = 7) -> tuple[float, float]:
    if len(diffs) < 2:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    n = len(diffs)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(BOOT))
    return means[int(0.025 * BOOT)], means[int(0.975 * BOOT) - 1]


def fmt(v: float, f: str) -> str:
    if math.isnan(v):
        return "n/a"
    return f.format(v)


LOC_COLS = ["func@1", "func@5", "func@10", "file@1", "file@5", "all_gold", "recall@10", "mrr"]
# how each localization column is read from a run; tokens and wall time are the cost columns beside them
LOC_GET = {
    **{c: (lambda r, c=c: r["loc"].get(c)) for c in LOC_COLS},
    "tok": lambda r: float((r.get("tokens") or {}).get("total_in") or 0),
    "wall": lambda r: float(r.get("wall_s") or 0),
}
# the paired deltas vs A, and how each is printed
LOC_DELTAS = {"func@10": "{:+.3f}", "file@5": "{:+.3f}", "all_gold": "{:+.3f}", "tok": "{:+,.0f}"}


def _delta_cell(diffs: list[float], f: str) -> str:
    """A mean paired difference with its 95% bootstrap CI, or "-" when no task is paired."""
    if not diffs:
        return "-"
    lo, hi = boot_ci(diffs)
    return f"{f.format(mean(diffs))} [{fmt(lo, f)}, {fmt(hi, f)}]"


def loc_section(rows: list[dict], arms: list[str], out: dict) -> list[str]:
    """Localization and change tasks on the retrieval tier's metrics, so the agent tier (R5) reads like the ladder:
    per arm, then paired deltas vs A on func@10 and tokens (bootstrap CI over tasks). Empty when no run has them."""
    by_arm = _loc_runs_by_arm(rows, arms)
    if not by_arm:
        return []
    out["loc"] = {a: _loc_means(rs) for a, rs in by_arm.items()}
    per = _loc_task_means([r for rs in by_arm.values() for r in rs])
    return [
        "## Localization (ranked answers; LocAgent rule: all gold in the first k, gold capped at k)",
        "",
        "| arm | runs | " + " | ".join(LOC_COLS) + " | tokens in | wall s |",
        "|" + "---|" * (len(LOC_COLS) + 4),
        *(_loc_arm_line(a, m) for a, m in out["loc"].items()),
        "",
        "| delta | tasks | func@10 | file@5 | all_gold | tokens in |",
        "|---|---|---|---|---|---|",
        *(_loc_delta_line(a, per) for a in by_arm if a != "A"),
        "",
    ]


def _loc_runs_by_arm(rows: list[dict], arms: list[str]) -> dict[str, list[dict]]:
    """{arm: its runs that carry localization scores}, in report order; an arm with none is left out."""
    by_arm = {a: [r for r in rows if r["arm"] == a and r.get("loc")] for a in arms}
    return {a: rs for a, rs in by_arm.items() if rs}


def _loc_means(rows: list[dict]) -> dict:
    """One arm's mean per run of every localization column, its cost, and its run count."""
    means = {c: known_mean(LOC_GET[c](r) for r in rows) for c in LOC_COLS}
    return {**means, "tok_in": mean(LOC_GET["tok"](r) for r in rows), "wall_s": mean(LOC_GET["wall"](r) for r in rows), "runs": len(rows)}


def _loc_arm_line(arm: str, m: dict) -> str:
    return f"| {arm} | {m['runs']} | " + " | ".join(fmt(m[c], "{:.3f}") for c in LOC_COLS) + f" | {m['tok_in']:,.0f} | {m['wall_s']:.0f} |"


def _loc_task_means(rows: list[dict]) -> dict[str, dict[str, dict[str, float]]]:
    """{arm: {task: {column: mean over seeds}}}: the unit the paired deltas are taken over."""
    return {a: _task_means(rs, LOC_GET) for a, rs in _by_arm(rows).items()}


def _loc_delta_line(arm: str, per: dict[str, dict[str, dict[str, float]]]) -> str:
    """arm - A, paired by task: the tasks both ran, then each delta column with its CI."""
    base = per.get("A", {})
    common = sorted(set(base) & set(per[arm]))
    cells = [f"{arm}-A", str(len(common))]
    cells += [_delta_cell(_pair_diffs(per[arm], base, c), f) for c, f in LOC_DELTAS.items()]
    return "| " + " | ".join(cells) + " |"


R6_PRIMARY = ("func@5", "file@5")  # BEAT_SOTA A17: primary, co-primary; Holm across the two
R6_METRICS = [*R6_PRIMARY, "func@1", "file@1", "recall@10"]  # all but the primaries are descriptive
R6_COMPETITOR_ARMS = ("D",)  # an agent as shipped, without code-intel: the competitors of BEAT_SOTA A8's bar R6
R6_RATIO = 0.2  # ours must take at most 1/5 of the competitor's wall time and 1/5 of its cost


ARM_ORDER = ["A", "B", "C", "P", "S", "G", "K", "KC", "D", "DS", "R", "RL"]


def arm_order(label: str) -> tuple[int, str]:
    """Report order: the arms in ARM_ORDER (a label "A:<model>" by its arm), then the label."""
    base = label.split(":")[0]
    return (ARM_ORDER.index(base) if base in ARM_ORDER else len(ARM_ORDER), label)


def config_of(r: dict) -> str:
    return f"{r.get('agent', 'claude')}/{r.get('model')}/{r['arm']}"


def label_configs(rows: list[dict]) -> list[dict]:
    """With runs of several agents or models, an arm's label names its model too, so no table pools two of them."""
    if len({(r.get("agent", "claude"), r.get("model")) for r in rows}) <= 1:
        return rows
    return [dict(r, arm=f"{r['arm']}:{r.get('model')}") for r in rows]


def r6_section(rows: list[dict], out: dict, picks: dict | None = None) -> list[str]:
    """BEAT_SOTA A8 bar R6 under A17's rules: one picked configuration of ours against one picked agent as shipped
    (picked on DEV: by this batch's func@5 when it is DEV, else from the DEV report's picks), per group (pooled, each
    language, each A16 stratum). func@5 and file@5 are tested (A17) with Holm across the two; our wall time and cost
    must each be at most 1/5 of theirs. Empty unless both sides have localization runs."""
    by_cfg = _r6_configs(rows)
    pick = picks or _r6_pick(by_cfg)
    if not pick:
        return []
    missing = [pick[side] for side in ("theirs", "ours") if pick[side] not in by_cfg]
    if missing:
        return ["## R6 head-to-head", "", f"The DEV picks {missing} have no runs in this batch: no R6 bar.", ""]
    picked = by_cfg[pick["theirs"]] + by_cfg[pick["ours"]]
    groups = {label: _r6_group([r for r in picked if keep(r)], pick) for label, keep in _r6_groups(picked)}
    out["r6"] = {"configs": {c: _r6_config_means(rs) for c, rs in by_cfg.items()}, "picks": pick, "groups": groups}
    return _r6_lines(out["r6"])


def _r6_pick(by_cfg: dict[str, list[dict]]) -> dict | None:
    """DEV: the best agent as shipped and our best configuration, by func@5; None unless both sides ran."""
    theirs = [c for c, rs in by_cfg.items() if rs[0]["arm"] in R6_COMPETITOR_ARMS]
    ours = [c for c in by_cfg if c not in theirs]
    if not theirs or not ours:
        return None
    return {"theirs": _r6_best(theirs, by_cfg), "ours": _r6_best(ours, by_cfg), "on": "this batch (DEV)"}


def _r6_lines(r6: dict) -> list[str]:
    """The configurations table, the picks, then one line per group and metric."""
    pick = r6["picks"]
    return [
        "## R6 head-to-head (BEAT_SOTA A8, A17 rules): the agents as shipped (arm D) vs code-intel",
        "",
        "| config | runs | " + " | ".join(R6_METRICS) + " | wall s | $ / run | tokens / run |",
        "|" + "---|" * (len(R6_METRICS) + 5),
        *(_r6_config_line(c, m) for c, m in r6["configs"].items()),
        "",
        f"Picked on {pick['on']}: ours **{pick['ours']}** vs theirs **{pick['theirs']}** (by func@5). Per task: "
        f"the median of its runs. Tests: bootstrap if >= {stats.MIN_DISCORDANT} discordant tasks, else exact sign "
        "test; Holm across func@5 and file@5; func@1, file@1, recall@10 and the gold-size groups are descriptive.",
        "",
        "| group | metric | tasks | ours | theirs | delta [95% CI] | test (discordant: W/L) | p | p Holm | wall ratio | $ ratio | bar |",
        "|" + "---|" * 12,
        *(line for g, b in r6["groups"].items() for line in _r6_group_lines(g, b)),
        "",
    ]


def _r6_group_lines(group: str, b: dict) -> list[str]:
    lines = []
    for m, t in b["tests"].items():
        ci = f" [{fmt(t['ci'][0], '{:+.3f}')}, {fmt(t['ci'][1], '{:+.3f}')}]" if t["ci"] else ""
        p_holm = fmt(b["holm"][m], "{:.3g}") if m in b["holm"] else "-"
        bar = (b["verdict"] if group.split(" ")[0] not in DESCRIPTIVE_GROUPS else "descriptive") if m == R6_PRIMARY[0] else ""
        lines.append(
            f"| {group} | {m} | {t['tasks']} | {fmt(b['ours'][m], '{:.3f}')} | {fmt(b['theirs'][m], '{:.3f}')} "
            f"| {fmt(t['delta'], '{:+.3f}')}{ci} | {t['method']} ({t['discordant']}: {t['wins']}/{t['losses']}) "
            f"| {fmt(t['p'], '{:.3g}')} | {p_holm} | {b['wall_ratio']} | {b['cost_ratio']} | {bar} |"
        )
    return lines


def _r6_configs(rows: list[dict]) -> dict[str, list[dict]]:
    """{agent/model/arm: its valid localization runs}"""
    by_cfg: dict[str, list[dict]] = defaultdict(list)
    for r in rows:
        if r.get("loc") and not r.get("harness_error"):
            by_cfg[config_of(r)].append(r)
    return by_cfg


def _r6_groups(rows: list[dict]) -> list[tuple[str, Callable[[dict], bool]]]:
    """pooled, then each language, each A16 stratum (H1 hard, H2 multi-file, H3 unnamed) and each gold size (from
    retag) the runs carry."""
    labels = sorted({g for r in rows for g in _row_groups(r)}, key=_group_order)
    return [("pooled", lambda r: True), *((g, lambda r, g=g: g in _row_groups(r)) for g in labels)]


GROUP_KINDS = ("language", "stratum", "gold")
DESCRIPTIVE_GROUPS = ("gold",)  # shown, never a verdict


def _row_groups(r: dict) -> list[str]:
    """The R6 groups one run belongs to, besides pooled."""
    lang = [f"language {r['language']}"] if r.get("language") else []
    gold = [f"gold {r['gold_size']}"] if r.get("gold_size") else []
    return [*lang, *(f"stratum {s}" for s in r.get("strata") or []), *gold]


def _group_order(label: str) -> tuple:
    """Languages, then strata (each by name), then gold sizes from small to large."""
    kind, value = label.split(" ", 1)
    size = next((i for i, (g, *_) in enumerate(GOLD_SIZES) if g == value), 0) if kind == "gold" else 0
    return GROUP_KINDS.index(kind), size, value


def _run_cost(r: dict) -> float:
    return float("nan") if r.get("cost_usd") is None else float(r["cost_usd"])


def _run_tokens(r: dict) -> float:
    t = r.get("tokens") or {}
    return float(t.get("total") or (t.get("total_in") or 0) + (t.get("output") or 0))


R6_GET = {
    **{m: (lambda r, m=m: r["loc"].get(m)) for m in R6_METRICS},
    "wall": lambda r: float(r.get("wall_s") or 0.0),
    "cost": _run_cost,
    "tokens": _run_tokens,
}


def _r6_config_means(rows: list[dict]) -> dict:
    return {"runs": len(rows), **{k: known_mean(get(r) for r in rows) for k, get in R6_GET.items()}}


def _r6_config_line(cfg: str, m: dict) -> str:
    return (
        f"| {cfg} | {m['runs']} | "
        + " | ".join(fmt(m[k], "{:.3f}") for k in R6_METRICS)
        + f" | {m['wall']:.0f} | {fmt(m['cost'], '{:.3f}')} | {m['tokens']:,.0f} |"
    )


def _r6_best(cfgs: list[str], by_cfg: dict[str, list[dict]]) -> str:
    """The configuration with the best mean (over tasks) of its per-task median func@5: A17's primary metric."""

    def score(c: str) -> float:
        m = known_mean(v.get(R6_PRIMARY[0]) for v in stats.task_medians(by_cfg[c], R6_GET).values())
        return -math.inf if math.isnan(m) else m

    return max(cfgs, key=score)


def _r6_group(rows: list[dict], pick: dict) -> dict:
    """The picked pair on one group's tasks: each metric's test, Holm on the primaries, the wall and $ ratios."""
    per = {side: stats.task_medians([r for r in rows if config_of(r) == pick[side]], R6_GET) for side in SIDES}
    tests = {m: stats.paired_test(_col(per["ours"], m), _col(per["theirs"], m)) for m in R6_METRICS}
    holm = stats.holm({m: tests[m]["p"] for m in R6_PRIMARY if not math.isnan(tests[m]["delta"])})
    ratio = {k: _ratio(per, k) for k in ("wall", "cost")}
    return {
        "tests": tests,
        "holm": holm,
        "wall_ratio": fmt(ratio["wall"], "{:.2f}"),
        "cost_ratio": fmt(ratio["cost"], "{:.2f}"),
        "min_runs": _min_runs(per),
        **{side: {m: known_mean(_col(per[side], m).values()) for m in R6_METRICS} for side in SIDES},
        "verdict": _r6_verdict(tests, holm, ratio),
    }


SIDES = ("ours", "theirs")


def _col(per: dict[str, dict], k: str) -> dict[str, float]:
    """{task: measure k} over the tasks where it applies."""
    return {t: v[k] for t, v in per.items() if k in v}


def _min_runs(per: dict[str, dict[str, dict]]) -> int:
    """The fewest runs any task had on either side (A17: agent arms need >= 3)."""
    return min((v["runs"] for side in per.values() for v in side.values()), default=0)


def _ratio(per: dict[str, dict[str, dict]], k: str) -> float:
    """Our mean of k over theirs, on the tasks both ran (an unknown cost makes it n/a)."""
    common = sorted(set(per["ours"]) & set(per["theirs"]))
    num, den = (mean(per[side][t][k] for t in common) if common else float("nan") for side in SIDES)
    return num / den if den else float("nan")


def _r6_verdict(tests: dict, holm: dict, ratio: dict) -> str:
    """MET when both primaries are better with a Holm-adjusted p below alpha, at <= 1/5 of the wall time and $."""
    missing = [f"{m} not significantly better" for m in R6_PRIMARY if not (tests[m]["delta"] > 0 and holm.get(m, 1.0) < stats.ALPHA)]
    missing += [f"{k} ratio > {R6_RATIO}" for k in ("wall", "cost") if not ratio[k] <= R6_RATIO]
    return "MET" if not missing else "not met: " + ", ".join(missing)


SKILL_ARMS = ("K", "KC")


def skills_section(rows: list[dict], arms: list[str], out: dict) -> list[str]:
    """Arms K / KC (the skill pack): how the skills were used, and what their listing costs at turn 1 against arm S
    (K = S + the pack, so K−S turn-1 tokens are the skill index and listing). Whether the agent checked after a
    code-intel call, or stopped early, is per run in diagnose_misses.py."""
    present = [a for a in arms if a.split(":")[0] in SKILL_ARMS]
    if not present:
        return []
    by_arm = defaultdict(list)
    for r in rows:
        by_arm[r["arm"]].append(r)
    out["skills"] = {a: _skill_use(by_arm[a]) for a in present}
    lines = [
        "## Skill pack (arms K, KC)",
        "",
        "| arm | runs | used a skill | skill before first Grep | CLI calls / run | skills used (calls) |",
        "|---|---|---|---|---|---|",
        *(_skill_line(a, u) for a, u in out["skills"].items()),
    ]
    s_label = next((a for a in arms if a.split(":")[0] == "S"), None)
    return [*lines, *(_skill_turn1(by_arm, present, s_label, out) if s_label else []), ""]


def _skill_line(arm: str, u: dict) -> str:
    names = ", ".join(f"{n} {c}" for n, c in u["by_name"].items()) or "-"
    return f"| {arm} | {u['runs']} | {u['used']:.0%} | {fmt(u['before_grep'], '{:.0%}')} | {u['cli']:.1f} | {names} |"


def _skill_turn1(by_arm: dict[str, list[dict]], present: list[str], s_label: str, out: dict) -> list[str]:
    """Turn-1 input tokens of each skill arm minus arm S's, paired by task."""
    s_turn1 = per_task(by_arm[s_label], "first_in")[s_label]
    deltas = {a: _paired(per_task(by_arm[a], "first_in")[a], s_turn1) for a in present}
    out["skills"]["turn1_minus_S"] = deltas
    return [
        "",
        f"turn-1 tokens in, paired by task against {s_label}: "
        + "; ".join(f"{a}−S {_delta_cell(d, '{:+,.0f}')}" for a, d in deltas.items()),
    ]


def _skill_use(rows: list[dict]) -> dict:
    """Share of runs that used a skill; of those, the share that used one before the first Grep; CLI calls per run;
    skills by number of calls."""
    used = [r for r in rows if r.get("used_skill")]
    names = Counter(n for r in rows for n in _listed(r, "skill_sequence"))
    known = [bool(r["skill_before_grep"]) for r in used if "skill_before_grep" in r]  # rows before e060687 lack it
    before = mean(known) if known else float("nan")
    return {
        "runs": len(rows),
        "used": len(used) / len(rows),
        "before_grep": before,
        "cli": mean(len(_listed(r, "cli_sequence")) for r in rows),
        "by_name": dict(names.most_common()),
    }


def _listed(r: dict, key: str) -> list:
    return r.get(key) or []


def _paired(a: dict[str, float], b: dict[str, float]) -> list[float]:
    return [a[t] - b[t] for t in sorted(set(a) & set(b))]


def build(rows: list[dict], r6_picks: dict | None = None) -> tuple[str, dict]:
    r6_rows, rows = rows, label_configs(rows)
    ok = [r for r in rows if not r.get("harness_error")]
    errs = [r for r in rows if r.get("harness_error")]
    arms = sorted({r["arm"] for r in ok}, key=arm_order)
    models = sorted({r.get("model") for r in ok})
    civ = sorted({r.get("ci_version") for r in ok})
    tasks = sorted({r["task_id"] for r in ok})
    out: dict = {"models": models, "ci_versions": civ, "n_tasks": len(tasks), "arms": {}, "deltas": {}, "classes": {}}
    lines = [
        "# Agent A/B report",
        "",
        f"- model: {', '.join(map(str, models))}; code-intel: {', '.join(map(str, civ))}",
        f"- {len(tasks)} tasks, {len(ok)} runs ({len(errs)} harness errors dropped)",
        "",
    ]

    # ---- per-arm table
    hdr = ["arm", "runs", "no answer"] + [m[1] for m in METRICS] + ["adoption %", "ci calls/run"]
    lines += ["## Per arm (mean per run)", "", "| " + " | ".join(hdr) + " |", "|" + "---|" * len(hdr)]
    for a in arms:
        rs = [r for r in ok if r["arm"] == a]
        noans = sum(1 for r in rs if not r.get("answer_ok"))
        vals = {m[0]: known_mean(m[2](r) for r in rs) for m in METRICS}
        adopt = (100.0 * mean(1.0 if r.get("used_ci") else 0.0 for r in rs)) if a != "A" else float("nan")
        cicalls = mean(float(r.get("n_ci_calls") or 0) for r in rs) if a != "A" else float("nan")
        out["arms"][a] = {"runs": len(rs), "no_answer": noans, **vals, "adoption_pct": adopt, "ci_calls": cicalls}
        cells = [a, str(len(rs)), str(noans)] + [fmt(vals[m[0]], m[3]) for m in METRICS] + [fmt(adopt, "{:.0f}"), fmt(cicalls, "{:.1f}")]
        lines.append("| " + " | ".join(cells) + " |")
    lines.append("")

    # ---- paired deltas vs A
    if "A" in arms and len(arms) > 1:
        lines += [
            "## Paired deltas vs arm A (mean over tasks, bootstrap 95% CI over tasks)",
            "",
            "| delta | tasks | " + " | ".join(next(m[1] for m in METRICS if m[0] == k) for k in DELTA_KEYS) + " |",
            "|" + "---|" * (len(DELTA_KEYS) + 2),
        ]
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
                rel = (d / base * 100) if base and not math.isnan(base) and k not in ("f1", "recall", "precision") else None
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
        lines += [
            "## Setup effect: arm S vs B and C (paired by task, bootstrap 95% CI)",
            "",
            "| delta | tasks | adoption pts | " + " | ".join(next(m[1] for m in METRICS if m[0] == k) for k in DELTA_KEYS) + " |",
            "|" + "---|" * (len(DELTA_KEYS) + 3),
        ]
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
            cells = [
                key,
                str(len(common_a)),
                (f"{fmt(mean(ad) if ad else float('nan'), '{:+.0f}')} [{fmt(lo, '{:+.0f}')}, {fmt(hi, '{:+.0f}')}]"),
            ]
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
                lines += [
                    "",
                    f"- Rules block in context: turn-1 prompt S − B = {block_tok:+,.0f} tokens over "
                    f"{len(common)} tasks"
                    + (" (≈ 0: CLAUDE.md was NOT loaded, so these S runs do not test the setup)" if abs(block_tok) < 100 else "."),
                ]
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
        out["grep_hook"] = {
            "runs": len(g_rows),
            "grep_calls": greps,
            "hook_calls": calls,
            "annotated": annotated,
            "chars_per_run_mean": mean(chars),
            "hook_ms_p50_median": p50s[len(p50s) // 2] if p50s else None,
            "hook_ms_max": mx,
            "failures": fails,
        }
        lines += [
            "## Grep hook (arm G = A + `code-intel setup --grep-hook`)",
            "",
            (
                f"- Fired on {calls} of {greps} Grep calls over {len(g_rows)} runs; {annotated} annotations added "
                f"({annotated / calls * 100 if calls else 0:.0f}% of calls); failures {fails}."
            ),
            (
                f"- Added context: {mean(chars):,.0f} chars per run on average (≈ {mean(chars) / 4:,.0f} tokens, "
                "carried by every later request of the run)."
            ),
            (
                f"- Hook work in-process: median of per-run p50 "
                f"{(p50s[len(p50s) // 2] if p50s else float('nan')):.1f} ms, max {mx:.1f} ms (interpreter start "
                "comes on top; see eval/agent_ab/grep_hook_bench.py)."
            ),
            "- Answer quality, tokens and turns: the G row of the deltas-vs-A table above.",
            "",
        ]

    # ---- tool-definition overhead: the turn-1 prompt grows by the MCP tool definitions + server instructions;
    # every later request re-sends them, so the overhead of a run is about (turn-1 delta) x (model requests)
    if "A" in arms and len(arms) > 1:
        f_in = per_task(ok, "first_in")
        reqs = per_task(ok, "requests")
        tin = per_task(ok, "tok_in")
        lines += [
            "## Tool-definition overhead vs arm A (turn-1 prompt size, paired by task)",
            "",
            (
                "| arm | turn-1 tokens in | overhead per request | est. overhead per run | share of tokens in | "
                "tokens in net of overhead | net delta vs A |"
            ),
            "|---|---|---|---|---|---|---|",
        ]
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
            out["overhead"][a] = {
                "first_in": mean(f_in[a][t] for t in common),
                "per_request": per_req,
                "per_run": per_run,
                "share_pct": share,
                "net_tok_in": mean(net),
                "net_delta": mean(net_d),
                "net_delta_ci95": [lo, hi],
            }
            lines.append(
                f"| {a} | {mean(f_in[a][t] for t in common):,.0f} | {per_req:+,.0f} | {per_run:+,.0f} | "
                f"{share:.0f}% | {mean(net):,.0f} | "
                + ("-" if a == "A" else f"{mean(net_d):+,.0f} [{fmt(lo, '{:+,.0f}')}, {fmt(hi, '{:+,.0f}')}]")
                + " |"
            )
        lines.append("")

    # ---- per tier (easy = ceiling controls, hard = the tasks the delta is about)
    tiers = sorted({r.get("tier", "hard") for r in ok})
    if len(tiers) > 1:
        lines += [
            "## Per tier (mean F1 | mean tokens in)",
            "",
            "| tier | tasks | " + " | ".join(arms) + " | " + " | ".join(f"F1 {a}-A" for a in arms if a != "A") + " |",
            "|" + "---|" * (2 + len(arms) + len([a for a in arms if a != "A"])),
        ]
        for tr in tiers:
            rt = [r for r in ok if r.get("tier", "hard") == tr]
            cells = [tr, str(len({r["task_id"] for r in rt}))]
            for a in arms:
                ra = [r for r in rt if r["arm"] == a]
                cells.append(
                    f"{mean(r.get('f1') or 0.0 for r in ra):.2f} \\| "
                    f"{mean((r.get('tokens') or {}).get('total_in', 0) for r in ra) / 1000:.0f}k"
                    if ra
                    else "-"
                )
            pt_f1 = per_task(rt, "f1")
            for a in arms:
                if a == "A":
                    continue
                common = sorted(set(pt_f1.get("A", {})) & set(pt_f1.get(a, {})))
                cells.append(_delta_cell([pt_f1[a][t] - pt_f1["A"][t] for t in common], "{:+.2f}"))
            lines.append("| " + " | ".join(cells) + " |")
        lines.append("")

    lines += loc_section(ok, arms, out)
    lines += skills_section(ok, arms, out)
    lines += r6_section(r6_rows, out, r6_picks)

    # ---- per class
    classes = sorted({r["class"] for r in ok})
    lines += [
        "## Per class (mean F1 | mean tokens in | adoption %)",
        "",
        "| class | tasks | " + " | ".join(arms) + " | " + " | ".join(f"F1 {a}-A" for a in arms if a != "A") + " |",
        "|" + "---|" * (2 + len(arms) + len([a for a in arms if a != "A"])),
    ]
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
            cells.append(f"{f1:.2f} \\| {tok / 1000:.0f}k" + (f" \\| {ad:.0f}%" if a != "A" else ""))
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
                lines.append(f"- {a}: " + ", ".join(f"{k} {v}" for k, v in sorted(tool_use[a].items(), key=lambda kv: -kv[1])))
        lines.append("")
    out["tool_use"] = {a: dict(v) for a, v in tool_use.items()}

    # ---- per task
    lines += [
        "## Per task (F1 mean over seeds; tokens in, k)",
        "",
        "| task | class | " + " | ".join(arms) + " |",
        "|" + "---|" * (2 + len(arms)),
    ]
    f1t, tokt = per_task(ok, "f1"), per_task(ok, "tok_in")
    cls = {r["task_id"]: r["class"] for r in ok}
    for t in tasks:
        cells = [t, cls[t]]
        for a in arms:
            if t in f1t.get(a, {}):
                cells.append(f"{f1t[a][t]:.2f} ({tokt[a][t] / 1000:.0f}k)")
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
    ap.add_argument(
        "--strata-from",
        default=None,
        help="a task yaml glob: rows take these tasks' language, strata and gold size by task id (tags that landed "
        "after the batch ran; the gold size groups R6)",
    )
    ap.add_argument(
        "--r6-picks",
        default=None,
        help="a DEV report's JSON: the R6 bar compares the configurations it "
        "picked (BEAT_SOTA A17: picked on DEV only); without it this batch is DEV and picks them",
    )
    a = ap.parse_args()
    rows = reprice(load(a.inputs))
    if a.strata_from:
        rows = retag(rows, a.strata_from)
    picks = None
    if a.r6_picks:
        picks = {**json.loads(Path(a.r6_picks).read_text())["r6"]["picks"], "on": f"DEV ({Path(a.r6_picks).name})"}
    md, data = build(rows, picks)
    first = Path(a.inputs[0])
    base = first if first.is_dir() else first.parent
    out = Path(a.out) if a.out else base / "report.md"
    out.write_text(md)
    Path(a.json or out.with_suffix(".json")).write_text(json.dumps(data, indent=1, default=str))
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
