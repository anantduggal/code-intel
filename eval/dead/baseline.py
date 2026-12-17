"""The baseline table: every tool on every fixture, graded by the independent oracles.

Per repo and tool:
    flagged      confirmed-tier definitions the tool reports (function / method / class / nested / module variable)
    precision    deletion oracle (deletion.py) on every flag, or a seeded random 50 when more. strict = dead / graded
                 (unsure counts as NOT dead: the bar's figure); lenient = dead / (graded - unsure)
    planted      recall of planted dead code (planted.py; confirmed tier) and its per-shape breakdown
    history      recall of real removed-dead-code cases (history.py; confirmed tier)
    F1           2PR / (P + R) with P strict, per recall oracle
The "possibly dead" tier of code-intel is graded the same way and reported on its own row: ADR 0007's
possibly-tier bar says the tier is shown by default only if its precision is >= 0.60.

    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.baseline grade --repo click   # flags + deletion verdicts
    PYTHONPATH=. ../venvs/oracle/bin/python -m eval.dead.baseline table                # markdown from results/
"""

from __future__ import annotations

import argparse
import json
import os
from collections import Counter

from eval.dead.deletion import grade_keys, sample_keys
from eval.dead.fixtures import FIXTURES, WORK
from eval.dead.symbols import Index, inventory
from eval.dead.tools import ALL_TOOLS, CODE_INTEL_TOOLS, current_names, graded, run_tool

SAMPLE = 50
BASELINE_TOOLS = ("code-intel-base", "code-intel-main", "code-intel-proto8", "vulture-60", "vulture-100")
TABLE_ORDER = ("code-intel-base", "code-intel-main", "code-intel-proto8", "code-intel-now", "code-intel", "vulture-60", "vulture-100")
MCP_KINDS = frozenset({"function", "method", "class"})  # the dead_code tool's query (code_intel/mcp/tools/dead_code.py:37)


def _precision(verdicts: dict, keys: list[str]) -> dict:
    c = Counter(verdicts[k].verdict for k in keys if k in verdicts)
    n = sum(c.values())
    dead, unsure = c.get("dead", 0), c.get("unsure", 0)
    return {
        "graded": n,
        "verdicts": dict(sorted(c.items())),
        "strict": round(dead / n, 3) if n else None,
        "lenient": round(dead / (n - unsure), 3) if n - unsure > 0 else None,
    }


def grade_repo(repo: str, tools: tuple[str, ...] = BASELINE_TOOLS, run_tests: bool = True) -> dict:
    fx = FIXTURES[repo]
    index = Index(inventory(fx.checkout))
    tag = f"{fx.name}@{fx.sha}"
    out: dict = {"repo": repo, "sha": fx.sha, "kind": fx.kind, "tools": {}}
    samples: dict[tuple[str, str], list[str]] = {}
    flags_by_tool = {}
    for tool in tools:
        if repo == "django" and tool in CODE_INTEL_TOOLS:
            # a Django build is ~16 min of CPU; builds of that size run only at a 1-min load <= 20 (shared machine)
            from eval.dead.planted import _wait_for_load

            print(f"  load before {tool}: {_wait_for_load():.1f}", flush=True)
        flags = run_tool(tool, fx.checkout, tag, index)
        flags_by_tool[tool] = flags
        for tier in ("confirmed", "possibly"):
            keys = [f.key for f in graded(flags, tier) if f.key is not None]
            if keys:
                samples[(tool, tier)] = sample_keys(keys, SAMPLE)
            # package code only: the view a library user runs (``vulture src/``); tests / examples / docs excluded
            pkg = [k for k in keys if _in_package(fx, k)]
            if pkg:
                samples[(tool, tier + "_pkg")] = sample_keys(pkg, SAMPLE)
    union = sorted({k for ks in samples.values() for k in ks})
    verdicts = grade_keys(fx, union, WORK / "deletion" / f"{fx.name}.jsonl", run_tests=run_tests)
    for tool in tools:
        flags = flags_by_tool[tool]
        row: dict = {}
        for tier in ("confirmed", "possibly", "confirmed_pkg", "possibly_pkg"):
            g = graded(flags, tier.removesuffix("_pkg"))
            if tier.endswith("_pkg"):
                g = [f for f in g if f.key is not None and _in_package(fx, f.key)]
            if not g and tier != "confirmed":
                continue
            row[tier] = {
                "flagged": len(g),
                "by_kind": dict(sorted(Counter(f.kind for f in g).items())),
                "mcp_visible": sum(f.kind in _mcp_kinds(tool) for f in g) if tool in CODE_INTEL_TOOLS else None,
                "keys": sorted(f.key for f in g if f.key is not None),
                "precision": _precision(verdicts, samples.get((tool, tier), [])),
                "sample": samples.get((tool, tier), []),
            }
        imports = [f for f in flags if f.kind == "import" and f.tier == "confirmed"]
        row["unused_imports_flagged"] = len(imports)
        out["tools"][tool] = row
    out["pool"] = {"dead": _pool(repo), "n": len(_pool(repo))}
    path = WORK / "results" / f"baseline-{repo}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():  # a run on a subset of tools updates their rows and keeps the others
        prev = json.loads(path.read_text())
        merged = {**current_names(prev.get("tools", {})), **out["tools"]}
        pool = sorted(set(prev.get("pool", {}).get("dead", [])) | set(out["pool"]["dead"]))
        out = {**out, "tools": merged, "pool": {"dead": pool, "n": len(pool)}}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, indent=1))
    os.replace(tmp, path)
    return out


def _mcp_kinds(tool: str) -> frozenset[str]:
    # the branch under test lists constants too (main's query left them out: code_intel/mcp/tools/dead_code.py:37 at 81a8c9a)
    return MCP_KINDS | {"constant"} if tool == "code-intel" else MCP_KINDS


def _pool(repo: str) -> list[str]:
    """Pooled dead set (the TREC pooling idea): every symbol some tool flagged that the deletion oracle graded dead.

    Each tool's share of it is a recall figure on REAL code, not plants; a lower bound on the true dead set, since
    only graded (sampled) flags and the hand-labelled rows enter the pool.
    """
    cache = WORK / "deletion" / f"{repo}.jsonl"
    if not cache.exists():
        return []
    rows = [json.loads(line) for line in cache.read_text().splitlines() if line.strip()]
    return sorted({r["key"] for r in rows if r["verdict"] == "dead"})


def _in_package(fx, key: str) -> bool:
    file = key.split("::", 1)[0]
    return any(file.startswith(p + "/") for p in fx.packages)


def _f1(p: float | None, r: float | None) -> float | None:
    if p is None or r is None or p + r == 0:
        return None
    return round(2 * p * r / (p + r), 3)


def _fmt(x: float | None) -> str:
    return "—" if x is None else f"{x:.2f}"


def table(repos: list[str]) -> str:
    planted_all = {}
    for repo in repos:
        p = WORK / "results" / f"planted-{repo}.json"
        if p.exists():
            planted_all[repo] = json.loads(p.read_text())
    hist_path = WORK / "results" / "history.json"
    history = json.loads(hist_path.read_text()) if hist_path.exists() else {}
    lines = [
        "| repo | tool | confirmed flagged (MCP-visible) | precision strict / lenient (n) | verdicts | "
        "package code only: flagged, precision strict (n) | planted recall | history recall (n) | "
        "pooled recall (pool n) | F1 planted / history | possibly: flagged, precision strict (n) |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for repo in repos:
        bp = WORK / "results" / f"baseline-{repo}.json"
        if not bp.exists():
            continue
        base = json.loads(bp.read_text())
        pool = set(_pool(repo))
        tool_rows = current_names(base["tools"]).items()
        for tool, row in sorted(tool_rows, key=lambda kv: TABLE_ORDER.index(kv[0]) if kv[0] in TABLE_ORDER else 99):
            conf = row.get("confirmed", {"flagged": 0, "precision": {}, "mcp_visible": None})
            prec = conf.get("precision", {})
            pl = current_names(planted_all.get(repo, {}).get("per_tool", {})).get(tool, {})
            hr = current_names(history.get("per_repo", {}).get(repo, {}).get("per_tool", {})).get(tool, {})
            hn = history.get("per_repo", {}).get(repo, {}).get("n_cases")
            pr, hr_r = pl.get("recall_confirmed"), hr.get("recall_confirmed")
            poss = row.get("possibly")
            poss_txt = f"{poss['flagged']}, {_fmt(poss['precision'].get('strict'))} ({poss['precision'].get('graded')})" if poss else "—"
            mcp = f" ({conf['mcp_visible']})" if conf.get("mcp_visible") is not None else ""
            verd = ", ".join(f"{k} {v}" for k, v in prec.get("verdicts", {}).items())
            pk = row.get("confirmed_pkg")
            pkg_txt = f"{pk['flagged']}, {_fmt(pk['precision'].get('strict'))} ({pk['precision'].get('graded')})" if pk else "0"
            lines.append(
                f"| {repo} | {tool} | {conf['flagged']}{mcp} | {_fmt(prec.get('strict'))} / {_fmt(prec.get('lenient'))}"
                f" ({prec.get('graded', 0)}) | {verd} | {pkg_txt} | {_fmt(pr)} | {_fmt(hr_r)} ({hn if hn is not None else '—'}) | "
                f"{_fmt(len(pool & set(conf.get('keys', []))) / len(pool) if pool else None)} ({len(pool)}) | "
                f"{_fmt(_f1(prec.get('strict'), pr))} / {_fmt(_f1(prec.get('strict'), hr_r))} | {poss_txt} |"
            )
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("grade")
    g.add_argument("--repo", required=True, choices=sorted(FIXTURES))
    g.add_argument("--tools", nargs="*", default=list(BASELINE_TOOLS), choices=list(ALL_TOOLS))
    g.add_argument("--no-tests", action="store_true")
    t = sub.add_parser("table")
    t.add_argument("--repos", nargs="*", default=["click", "rich", "django", "code-intel"])
    args = ap.parse_args()
    if args.cmd == "grade":
        res = grade_repo(args.repo, tuple(args.tools), run_tests=not args.no_tests)
        print(
            json.dumps(
                {
                    t: {k: v for k, v in r.items() if k in ("confirmed", "possibly")}
                    and {tier: {kk: vv for kk, vv in r[tier].items() if kk != "sample"} for tier in ("confirmed", "possibly") if tier in r}
                    for t, r in res["tools"].items()
                },
                indent=1,
            )
        )
    else:
        print(table(args.repos))


if __name__ == "__main__":
    main()
