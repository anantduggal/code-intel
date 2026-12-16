"""Score `why` against `git log -L` (the exact commits that changed a symbol's lines); bars in eval/why/README.md.

usage: python eval/why/oracle.py <graph.db> <git dir> <n> <seed> <out.json>

<git dir> is the repository's .git directory, or a bare mirror at the commit the graph was built from.

The sample is saved to <out>.sample.json on the first run and reused after, so the symbols are fixed before any
result is seen. Prints and writes M1-M4, M7, M8 plus the reported-only shares; writes the PR and ref attributions to
<out>.prs.json / <out>.refs.json for M5 / M6.
"""

from __future__ import annotations

import json
import random
import statistics
import sys
import time
from pathlib import Path

from code_intel.advanced.budget import estimate_tokens
from code_intel.advanced.gitutil import run_git
from code_intel.advanced.why import _select, format_why, why
from code_intel.db import KuzuAdapter


def sample(adapter: KuzuAdapter, n: int, seed: int) -> list[dict]:
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Method', 'Class'] AND n.is_test = false "
        "AND n.end_line - n.start_line >= 2 RETURN n.id, n.file_path, n.start_line, n.end_line")
    rows = [r for r in rows if "test" not in r[1].lower() and not r[1].startswith(("docs/", "examples/"))]
    rows.sort()
    picked = random.Random(seed).sample(rows, min(n, len(rows)))
    return [{"id": r[0], "path": r[1], "start": int(r[2]), "end": int(r[3])} for r in picked]


def oracle(git_dir: Path, path: str, start: int, end: int) -> list[str]:
    out = run_git(".", "log", f"-L{start},{end}:{path}", "-s", "--format=%x1e%H", "HEAD", timeout=900, git_dir=git_dir)
    return [rec.strip()[:40] for rec in out.split("\x1e") if len(rec.strip()) >= 40]


def main() -> None:
    db, git_dir, n, seed, out = Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), Path(sys.argv[5])
    a = KuzuAdapter(db)
    a.init_db(read_only=True)
    sample_path = out.with_suffix(".sample.json")
    if sample_path.exists():
        items = json.loads(sample_path.read_text())
    else:
        items = sample(a, n, seed)
        sample_path.write_text(json.dumps(items, indent=1))
    roots = {"": Path(".")}
    rows, prs, refs = [], [], []
    for it in items:
        t0 = time.perf_counter()
        truth = oracle(git_dir, it["path"], it["start"], it["end"])
        oracle_ms = (time.perf_counter() - t0) * 1000
        d = why(a, it["id"], roots, git_dir=git_dir, rev="HEAD")
        text = format_why(d)
        fb = why(a, it["id"], roots, git_dir=git_dir, rev="HEAD", history=False)
        o = set(truth)
        cited = [c.sha for c in d.commits]
        shown = [c.sha for c in _select(d.commits, d.introduced, 8)]
        blame = {c.sha for c in fb.commits}
        rows.append({
            "id": it["id"], "oracle": len(truth), "oracle_ms": round(oracle_ms, 1), "mode": d.mode, "note": d.note,
            "ms": round(d.elapsed_ms, 1), "fallback_ms": round(fb.elapsed_ms, 1), "tokens": estimate_tokens(text),
            "cited": len(cited), "cited_in_oracle": len(set(cited) & o),
            "shown": len(shown), "shown_in_oracle": len(set(shown) & o),
            "blame": len(blame), "blame_in_oracle": len(blame & o),
            "intro_ok": bool(truth) and d.introduced is not None and d.introduced.sha == truth[-1],
            "fb_intro_ok": bool(truth) and fb.introduced is not None and fb.introduced.sha == truth[-1],
            "mechanical": sum(1 for c in d.commits if c.mechanical),
            "has_reason": any(c.reasons for c in d.commits), "has_ref": any(c.pr or c.refs for c in d.commits),
            "has_note": bool(d.code_notes), "has_doc": bool(d.docs),
        })
        for c in d.commits:
            if c.pr:
                prs.append({"sha": c.sha, "pr": c.pr, "via": c.pr_via, "subject": c.subject})
            for r in c.refs:
                refs.append({"sha": c.sha, "ref": r, "subject": c.subject, "body": c.body[:400]})
    ok = [r for r in rows if r["oracle"]]
    cited = sum(r["cited"] for r in ok)

    def pct(xs, q):
        xs = sorted(xs)
        return round(xs[min(len(xs) - 1, int(len(xs) * q))], 1) if xs else None

    report = {
        "n": len(rows), "with_history": len(ok), "oracle_median": statistics.median(r["oracle"] for r in ok) if ok else 0,
        "M1_history_mode": round(sum(r["mode"] == "history" for r in rows) / len(rows), 3),
        "M2_commit_precision": round(sum(r["cited_in_oracle"] for r in ok) / cited, 4) if cited else None,
        "M3_blame_recall_macro": round(statistics.mean(r["blame_in_oracle"] / r["oracle"] for r in ok), 3),
        "M3b_blame_intro": round(sum(r["fb_intro_ok"] for r in ok) / len(ok), 3),
        "M4_shown_recall_at8": round(statistics.mean(r["shown_in_oracle"] / min(8, r["oracle"]) for r in ok), 3),
        "intro_ok_default": round(sum(r["intro_ok"] for r in ok) / len(ok), 3),
        "M7_ms_p50": pct([r["ms"] for r in rows], 0.5), "M7_ms_p95": pct([r["ms"] for r in rows], 0.95),
        "fallback_ms_p50": pct([r["fallback_ms"] for r in rows], 0.5),
        "fallback_ms_p95": pct([r["fallback_ms"] for r in rows], 0.95),
        "oracle_ms_p50": pct([r["oracle_ms"] for r in rows], 0.5), "oracle_ms_p95": pct([r["oracle_ms"] for r in rows], 0.95),
        "M8_within_budget": round(sum(r["tokens"] <= 1500 for r in rows) / len(rows), 3),
        "tokens_p50": pct([r["tokens"] for r in rows], 0.5), "tokens_max": max(r["tokens"] for r in rows),
        "mechanical_share": round(sum(r["mechanical"] for r in ok) / cited, 3) if cited else None,
        "share_with_reason": round(sum(r["has_reason"] for r in rows) / len(rows), 3),
        "share_with_pr_or_ref": round(sum(r["has_ref"] for r in rows) / len(rows), 3),
        "share_with_code_note": round(sum(r["has_note"] for r in rows) / len(rows), 3),
        "share_with_doc": round(sum(r["has_doc"] for r in rows) / len(rows), 3),
        "prs_attached": len(prs), "refs_parsed": len(refs),
    }
    out.write_text(json.dumps({"report": report, "rows": rows}, indent=1))
    out.with_suffix(".prs.json").write_text(json.dumps(prs, indent=1))
    out.with_suffix(".refs.json").write_text(json.dumps(refs, indent=1))
    print(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
