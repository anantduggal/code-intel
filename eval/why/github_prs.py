"""M5 / M5b: check why's PR attributions against GitHub's commit -> pulls API (an independent oracle).

usage: python eval/why/github_prs.py <graph.db> <git dir> <owner/repo> <oracle out.json> <n> <seed> <result.json>

Reruns `why` on the saved sample, collects the commits it shows, draws n of them at random and asks
GET https://api.github.com/repos/<owner/repo>/commits/<sha>/pulls (public repos only; no token, generic User-Agent).
Truth: the merged PRs the API lists for the commit.
  precision = shown PR attributions that are among the API's merged PRs
  recall    = commits with a merged PR on GitHub where why attached one of them
Responses are cached next to the result, so a rerun makes no new requests.
"""

from __future__ import annotations

import http.client
import json
import random
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from code_intel.advanced.why import why
from code_intel.db import KuzuAdapter


def pulls(slug: str, sha: str) -> list[dict]:
    req = urllib.request.Request(f"https://api.github.com/repos/{slug}/commits/{sha}/pulls",
                                 headers={"Accept": "application/vnd.github+json", "User-Agent": "code-intel-eval"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read())
        except http.client.IncompleteRead:
            time.sleep(1 + attempt)
    raise TimeoutError(f"incomplete reads for {sha}")


def main() -> None:
    db, git_dir, slug, eval_out, n, seed, out = sys.argv[1:8]
    a = KuzuAdapter(Path(db))
    a.init_db(read_only=True)
    sample = json.loads(Path(eval_out).with_suffix(".sample.json").read_text())
    shown: dict[str, int | None] = {}
    for it in sample:
        r = why(a, it["id"], {"": Path(".")}, git_dir=Path(git_dir), rev="HEAD")
        for c in r.shown:
            shown[c.sha] = c.pr
    picked = random.Random(int(seed)).sample(sorted(shown), min(int(n), len(shown)))
    cache_path = Path(out).with_suffix(".cache.json")
    cache = json.loads(cache_path.read_text()) if cache_path.exists() else {}
    rows = []
    for sha in picked:
        if sha not in cache:
            try:
                cache[sha] = [{"number": p["number"], "merged": bool(p.get("merged_at"))} for p in pulls(slug, sha)]
            except urllib.error.HTTPError as exc:
                cache[sha] = {"error": exc.code}
            except (urllib.error.URLError, TimeoutError) as exc:
                print(f"network unavailable: {exc}")
                break
            cache_path.write_text(json.dumps(cache, indent=1))
            time.sleep(0.5)
        got = cache[sha]
        if isinstance(got, dict):
            continue
        merged = {p["number"] for p in got if p["merged"]}
        rows.append({"sha": sha, "ours": shown[sha], "github_merged": sorted(merged)})
    attached = [r for r in rows if r["ours"]]
    linked = [r for r in rows if r["github_merged"]]
    report = {
        "repo": slug, "checked": len(rows), "with_our_pr": len(attached), "with_github_pr": len(linked),
        "M5_precision": round(sum(r["ours"] in r["github_merged"] for r in attached) / len(attached), 3) if attached else None,
        "M5b_recall": round(sum(r["ours"] in r["github_merged"] for r in linked) / len(linked), 3) if linked else None,
        "misses": [r for r in rows if (r["ours"] or r["github_merged"]) and r["ours"] not in r["github_merged"]],
    }
    Path(out).write_text(json.dumps({"report": report, "rows": rows}, indent=1))
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
