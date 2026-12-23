"""Retrieval eval for the ``query`` tool.

Usage (from the code-intel checkout, after ``code-intel build --repo R --db R/.code-intel/graph.db``)::

    uv run --python 3.12 python eval/retrieval/run.py --repo R [--retriever legacy|engine] \\
        [--concept eval/retrieval/concept_self.json] [--out result.json] [--baseline before.json]

Retrievers:
- ``legacy``: what the ``query`` tool does today without an embedding provider -- BM25 over the metadata records,
  ``top_k`` results, scope applied after the cut (code_intel/explorer/app.py BM25 path + query.py post-filter).
- ``engine``: ``search.engine.load_search_engine`` -- the fused path the tool uses once it exists.

Metrics per query set: hit@1, recall@10 (any gold id in the top 10), MRR@10; nonsense: share returning 0 results;
scoped: lists cut short (< top_k results although >= top_k in-scope documents match); p50/p95 latency.
"""

from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from queries import QuerySet, build_query_sets, is_test_node, load_graph

from code_intel.freshness.revisions import graph_dir

Retriever = Callable[[str, int, bool], list[str]]


def legacy_retriever(index_dir: Path) -> tuple[Retriever, int]:
    from search.bm25 import BM25Index

    index = BM25Index.load(index_dir / "bm25_index.json")
    graph = load_graph(index_dir)
    test_ids = {n.id for n in graph.iter_nodes() if is_test_node(n)}

    def retrieve(q: str, top_k: int, include_tests: bool) -> list[str]:
        ids = [doc_id for doc_id, _ in index.search(q, top_k=top_k)]
        if not include_tests:  # today's scope semantics: filter AFTER the top-k cut
            ids = [i for i in ids if i not in test_ids]
        return ids

    return retrieve, len(test_ids)


def engine_retriever(index_dir: Path, repo_root: Path, semantic: bool = False) -> tuple[Retriever, int]:
    """The engine as the search tool runs it: hybrid with the local embedding index when ``semantic``."""
    from search.engine import load_search_engine
    from search.local_embed import load_local_semantic

    engine = load_search_engine(index_dir, repo_root)
    mode = "bm25"
    if semantic:
        found = load_local_semantic(index_dir)
        if found is None:
            raise SystemExit(f"--semantic: no usable local embedding index in {index_dir}")
        engine.semantic, spec = found
        engine.semantic_weight = spec.semantic_weight
        mode = "hybrid"

    def retrieve(q: str, top_k: int, include_tests: bool) -> list[str]:
        return [r.node_id for r in engine.search(q, top_k=top_k, include_tests=include_tests, mode=mode)]

    return retrieve, 0


def _metrics(ranked: list[list[str]], gold: list[set[str]]) -> dict[str, float]:
    n = max(len(gold), 1)
    h1 = sum(1 for r, g in zip(ranked, gold) if r[:1] and r[0] in g)
    r10 = sum(1 for r, g in zip(ranked, gold) if any(d in g for d in r[:10]))
    mrr = 0.0
    for r, g in zip(ranked, gold):
        for pos, d in enumerate(r[:10], 1):
            if d in g:
                mrr += 1 / pos
                break
    return {"n": len(gold), "hit@1": round(h1 / n, 3), "recall@10": round(r10 / n, 3), "mrr@10": round(mrr / n, 3)}


def evaluate(retrieve: Retriever, sets: dict[str, QuerySet], top_k: int = 10) -> dict[str, dict]:
    out: dict[str, dict] = {}
    latencies: list[float] = []
    for name, qs in sets.items():
        ranked: list[list[str]] = []
        for q in qs.queries:
            t0 = time.perf_counter()
            ranked.append(retrieve(q, top_k, qs.include_tests))
            latencies.append((time.perf_counter() - t0) * 1000)
        if name == "nonsense":
            zero = sum(1 for r in ranked if not r)
            out[name] = {"n": len(ranked), "zero_results": zero}
            continue
        m = _metrics(ranked, qs.gold)
        if name == "scoped":
            m["short_lists"] = sum(1 for r in ranked if len(r) < top_k)
        out[name] = m
    latencies.sort()
    out["latency_ms"] = {
        "p50": round(statistics.median(latencies), 1),
        "p95": round(latencies[max(0, int(0.95 * len(latencies)) - 1)], 1),
        "n": len(latencies),
    }
    return out


def _git_sha(path: Path) -> str:
    try:
        return subprocess.run(["git", "-C", str(path), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def _table(result: dict, baseline: dict | None) -> str:
    def cell(cls: str, key: str) -> str:
        now = result.get(cls, {}).get(key)
        if now is None:
            return "-"
        if baseline is None or baseline.get(cls, {}).get(key) is None:
            return f"{now}"
        return f"{baseline[cls][key]} -> {now}"

    lines = ["| set | n | hit@1 | recall@10 | MRR@10 | extra |", "|---|---|---|---|---|---|"]
    for cls in ("exact", "literal", "concept", "scoped"):
        if cls in result:
            extra = f"short lists {cell(cls, 'short_lists')}" if cls == "scoped" else ""
            lines.append(f"| {cls} | {result[cls]['n']} | {cell(cls, 'hit@1')} | {cell(cls, 'recall@10')} | {cell(cls, 'mrr@10')} | {extra} |")
    if "nonsense" in result:
        lines.append(f"| nonsense | {result['nonsense']['n']} | - | - | - | zero results {cell('nonsense', 'zero_results')} |")
    lines.append(f"| latency ms | {result['latency_ms']['n']} | - | - | - | p50 {cell('latency_ms', 'p50')}, p95 {cell('latency_ms', 'p95')} |")
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--index", type=Path, default=None, help="a state folder or a revision's folder; default: <repo>/.code-intel")
    ap.add_argument("--retriever", choices=["legacy", "engine"], default="legacy")
    ap.add_argument("--concept", type=Path, default=None)
    ap.add_argument("--top-k", type=int, default=10)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--baseline", type=Path, default=None)
    ap.add_argument("--semantic", action="store_true", help="engine: hybrid with the local embedding index")
    args = ap.parse_args()

    repo = args.repo.resolve()
    index_dir = graph_dir((args.index or repo / ".code-intel").resolve() / "graph.db")  # the published revision
    sets = build_query_sets(index_dir, repo, args.concept)
    t0 = time.perf_counter()
    if args.retriever == "legacy":
        retrieve, _ = legacy_retriever(index_dir)
    else:
        retrieve, _ = engine_retriever(index_dir, repo, semantic=args.semantic)
    load_ms = round((time.perf_counter() - t0) * 1000)
    result = evaluate(retrieve, sets, args.top_k)
    result["meta"] = {
        "repo": repo.name,
        "repo_sha": _git_sha(repo),
        "code_intel_sha": _git_sha(Path(__file__).resolve().parents[2]),
        "retriever": args.retriever + ("+semantic" if args.semantic else ""),
        "load_ms": load_ms,
        "query_counts": {k: len(v.queries) for k, v in sets.items()},
    }
    baseline = json.loads(args.baseline.read_text()) if args.baseline else None
    print(f"## {repo.name} @ {result['meta']['repo_sha']} -- retriever={args.retriever} "
          f"(code-intel {result['meta']['code_intel_sha']}, load {load_ms} ms)\n")
    print(_table(result, baseline))
    if args.out:
        args.out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    main()
