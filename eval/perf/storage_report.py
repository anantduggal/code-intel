"""Summarize independent storage trials and reject stored row differences."""

import json
import sys
from pathlib import Path

VARIANTS = ("kuzu", "ladybug", "kuzu-memory", "ladybug-memory")


def report(root: Path):
    print(f"\n## {root.name}\n")
    print("|Repo|Driver|Buffer MiB|Max GiB|Load s|Reopen ms|Lookup ms|Neighbors ms|Count ms|Peak MiB|Rows identical|")
    print("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|")
    fields = {}
    failed = False
    for repo in sorted(p for p in root.iterdir() if p.is_dir()):
        reference = None
        for variant in VARIANTS:
            trial = json.loads((repo / variant / "summary.json").read_text())
            limits = trial.get("opens", [{}])
            if any(limit != limits[0] for limit in limits):
                raise ValueError(f"{repo}/{variant} changed limits on reopen")
            pool = limits[0].get("buffer_pool_size")
            maximum = limits[0].get("max_db_size")
            hashes = trial["nodes"], trial["edges"]
            if reference is None:
                reference = hashes
                fields[repo.name] = trial["fields"]
            ok = hashes == reference
            failed |= not ok
            reopen = f"{trial['open_s']*1000:.2f}" if "open_s" in trial else "—"
            print(f"|{repo.name}|{variant}|{pool >> 20 if pool else 'auto'}|{maximum >> 30 if maximum else 'default'}|"
                  f"{trial['load_s']:.3f}|{reopen}|{trial['lookup']['median_ms']:.3f}|"
                  f"{trial['neighbors']['median_ms']:.3f}|{trial['count']['median_ms']:.3f}|"
                  f"{trial['peak_rss_bytes']/2**20:.1f}|{ok}|")
    print("\nOptional columns on Kuzu disk, median Arrow conversion ms / KiB / populated rows\n")
    print("|Repo|Parameters|Line span|Docstring|Decorators|Type links|")
    print("|---|---:|---:|---:|---:|---:|")
    for name, stats in fields.items():
        cells = [f"{s['median_s']*1000:.2f} / {s['bytes']/1024:.0f} / {s['populated']}" for s in stats.values()]
        print(f"|{name}|" + "|".join(cells) + "|")
    return failed


if __name__ == "__main__":
    # A list, not a generator: every report must print even after one fails (any() would stop at the first True).
    sys.exit(any([report(Path(arg)) for arg in sys.argv[1:]]))  # noqa: C419
