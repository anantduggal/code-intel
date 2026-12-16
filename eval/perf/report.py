"""Render one or more benchmark runs, without silently mixing cold fallbacks and PR hits."""

import json
import sys
from collections import Counter
from pathlib import Path


def render(directory):
    rows = [json.loads(s) for s in (directory / "results.jsonl").read_text().splitlines()]
    print(f"\n## {directory.name}\n")
    print("| Repo | Files | Path | Build s | First answer s | Analytics s | Server s | Cold ms | Warm p50 ms | Build MiB | Server MiB |")
    print("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
    stages = {}
    for row in rows:
        name = row["name"]
        count = row["size"] or "full"
        mode = row.get("mode", "failed")
        if not row.get("hit"):
            mode += " (no hit)"

        def number(key, scale=1.0, row=row):  # bind this iteration's row (B023); scale is fractional for byte -> MiB
            value = row.get(key)
            return "—" if value is None else f"{value * scale:.3f}"

        print(f'| {name} | {count} | {mode} | {number("build_s")} | {number("first_query_s")} | {number("analytics_s")} | '
              f'{number("startup_s")} | {number("query_s", 1000)} | {number("warm_median_s", 1000)} | '
              f'{number("peak_rss_bytes", 2**-20)} | {number("server_rss_bytes", 2**-20)} |')
        if row.get("stages"):
            totals = Counter()
            for item in row["stages"]:
                totals[item["stage"]] += item["wall_s"]
            stages[f"{name}/{count}"] = totals
    if not stages:
        return
    print("\n| Stage (s) | " + " | ".join(stages) + " |")
    print("|---|" + "---:|" * len(stages))
    for name in dict.fromkeys(key for col in stages.values() for key in col):
        values = [f"{col[name]:.3f}" if name in col else "—" for col in stages.values()]
        print(f"| {name} | " + " | ".join(values) + " |")


if __name__ == "__main__":
    for arg in sys.argv[1:]:
        render(Path(arg))
