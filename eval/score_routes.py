#!/usr/bin/env python3
"""Score framework route extraction against hand-listed routes (eval/labels/routes/*.tsv).

Usage (from the repo root, after ``code-intel build --repo <ROOT> --db <OUT>/graph.db``, ROOT the pinned clone):
    uv run --python 3.12 python eval/score_routes.py --graph <OUT> --repo <ROOT> --truth eval/labels/routes/<app>.tsv \
        [--under <graph path prefix the label file names>] [--frontend <ROOT>]

A TypeScript / JavaScript app is built with ``--frontend <ROOT>`` too (its files sit under ``frontend/`` in the
graph); pass the same ``--frontend`` here.

The framework plug-ins run again over the built graph, so every route declaration counts once (the graph merges
declarations of the same method and path into one Endpoint node). A truth row matches an extracted route with the
same method and canonical path; ``--lenient`` also lets an extracted ``ANY`` route match any method. Reports
precision and recall over routes, and handler accuracy over matched rows whose truth names a handler.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from code_intel.graph import KnowledgeGraph  # noqa: E402
from pipeline.frameworks import load_frameworks  # noqa: E402
from pipeline.frameworks.context import FrameworkCtx  # noqa: E402
from pipeline.frameworks.stage import repo_sections  # noqa: E402


def truth_rows(path: Path) -> list[dict[str, str]]:
    lines = [ln for ln in path.read_text(encoding="utf-8").splitlines() if ln and not ln.startswith("#")]
    return list(csv.DictReader(lines, delimiter="\t"))


def extract(graph_path: Path, repo: Path, under: str = "", frontend: Path | None = None) -> list[dict[str, str]]:
    pickle = graph_path / "graph.pickle" if graph_path.is_dir() else graph_path
    graph, _ = KnowledgeGraph.deserialize(pickle)
    sections = repo_sections(repo)
    roots = [("", repo)] + ([("frontend/", frontend)] if frontend is not None else [])
    ctx = FrameworkCtx(graph, roots, config=sections)
    out = []
    for plugin in load_frameworks(sections):
        for hit in plugin.endpoints(ctx):
            if not hit.file_path.startswith(under):
                continue
            out.append({"method": hit.method, "path": hit.path, "handler": hit.handler_id or "-",
                        "framework": hit.framework, "where": f"{hit.file_path}:{hit.line}"})
    return out


def score(truth: list[dict[str, str]], hits: list[dict[str, str]], lenient: bool) -> dict:
    free = list(range(len(hits)))
    matched: list[tuple[dict, dict]] = []
    missed = []
    def first(cands: list[int]) -> int | None:
        # among equal routes, the hit whose handler is the truth's (several apps can each serve GET /)
        return next((i for i in cands if hits[i]["handler"] == row["handler"]), cands[0] if cands else None)

    for row in truth:
        pick = first([i for i in free if hits[i]["method"] == row["method"] and hits[i]["path"] == row["path"]])
        if pick is None and lenient:
            pick = first([i for i in free if hits[i]["method"] == "ANY" and hits[i]["path"] == row["path"]])
        if pick is None:
            missed.append(row)
            continue
        free.remove(pick)
        matched.append((row, hits[pick]))
    extra = [hits[i] for i in free]
    named = [(r, h) for r, h in matched if r["handler"] != "-"]
    return {
        "truth": len(truth),
        "extracted": len(hits),
        "matched": len(matched),
        "precision": round(len(matched) / len(hits), 3) if hits else None,
        "recall": round(len(matched) / len(truth), 3) if truth else None,
        "handler_accuracy": round(sum(r["handler"] == h["handler"] for r, h in named) / len(named), 3) if named else None,
        "handler_wrong": [{"route": f'{r["method"]} {r["path"]}', "want": r["handler"], "got": h["handler"]}
                          for r, h in named if r["handler"] != h["handler"]],
        "missed": [f'{r["method"]} {r["path"]}' for r in missed],
        "extra": [f'{h["method"]} {h["path"]} ({h["where"]})' for h in extra],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--graph", required=True, type=Path, help="graph.pickle or the directory holding it")
    ap.add_argument("--repo", required=True, type=Path, help="the --repo path the graph was built from")
    ap.add_argument("--frontend", type=Path, help="the --frontend path the graph was built with (TS/JS apps)")
    ap.add_argument("--truth", required=True, type=Path, action="append", help="label TSV (repeatable)")
    ap.add_argument("--under", default="", help="only routes declared under this graph path prefix")
    ap.add_argument("--lenient", action="store_true", help="an extracted ANY route matches any method")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    hits = extract(args.graph, args.repo.resolve(), args.under, args.frontend.resolve() if args.frontend else None)
    truth = [row for t in args.truth for row in truth_rows(t)]
    result = {"strict": score(truth, hits, False), "lenient": score(truth, hits, True)}
    if args.json:
        print(json.dumps(result, indent=2))
        return
    for mode, r in result.items():
        print(f"[{mode}] truth {r['truth']}  extracted {r['extracted']}  matched {r['matched']}  "
              f"P {r['precision']}  R {r['recall']}  handler acc {r['handler_accuracy']}")
    r = result["lenient"]
    for key in ("missed", "extra", "handler_wrong"):
        for item in r[key]:
            print(f"  {key}: {item}")


if __name__ == "__main__":
    main()
