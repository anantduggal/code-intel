"""CALLS precision and recall on PyCG's micro-benchmark (runtime-checked ground truth), per category.

The benchmark (https://github.com/vitsalis/PyCG, evaluation/micro-benchmark/snippets/<category>/<case>/) holds
small programs with a hand-written call graph, checked by running each case under a call recorder. This script
copies every case to a scratch git repo (the walker lists tracked files), builds the Python graph in-process
(walk, parse, imports, calls, heritage; it never runs the case's code) and compares edges.

Names follow the benchmark's convention:
  * a module is its file path without ``.py``, ``/`` -> ``.``, a trailing ``.__init__`` dropped;
  * a Function ``f`` is ``mod.f``, a Method ``C.m`` is ``mod.C.m``; module scope is ``mod``;
  * code-intel's Class caller (a class body) is the module, as in the benchmark;
  * a call to class C is ``C.__init__`` (C's own, else the nearest base's in the program), else dropped.
Scored edges have both ends inside the program's own modules: builtins, the stdlib and externals are not
counted (code-intel does not model them). Edges of tiers given with --exclude-tier are left out.

Usage:
    uv run python eval/pycg_micro.py --bench <micro-benchmark>/snippets [--out res.json] [--exclude-tier name_candidate]
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

_GIT_ENV = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _module(rel: str) -> str:
    mod = rel[:-3].replace("/", ".") if rel.endswith(".py") else rel.replace("/", ".")
    return mod.removesuffix(".__init__")


def _build(case: Path, scratch: Path):
    from pipeline.call_tracer import trace_calls
    from pipeline.file_walker import walk_repo
    from pipeline.heritage import analyze_heritage
    from pipeline.import_resolver import resolve_imports
    from pipeline.parser import parse_repo

    if scratch.exists():
        shutil.rmtree(scratch)
    shutil.copytree(case, scratch, ignore=shutil.ignore_patterns("callgraph.json", "README.md", "__pycache__"))
    subprocess.run(["git", "init", "-q"], cwd=scratch, check=True, env=_GIT_ENV)
    subprocess.run(["git", "add", "-A"], cwd=scratch, check=True, env=_GIT_ENV)
    graph = walk_repo(scratch)
    graph, table = parse_repo(graph, scratch)
    graph = resolve_imports(graph, table, scratch)
    graph = trace_calls(graph, table, scratch)
    return analyze_heritage(graph, table, scratch)  # EXTENDS edges, for an inherited ``__init__``


def _edges(graph, exclude: frozenset[str]) -> set[tuple[str, str]]:
    from code_intel.constants import EdgeType, NodeKind

    def name(nid: str) -> str | None:
        node = graph.get_node(nid)
        if node is None or node.file_path.startswith("<") or not node.file_path.endswith(".py"):
            return None
        mod = _module(node.file_path)
        if node.kind in (NodeKind.FILE, NodeKind.CLASS):
            return mod
        if node.kind in (NodeKind.FUNCTION, NodeKind.METHOD):
            return f"{mod}.{nid.rsplit(':', 2)[1]}"
        return None

    def init_of(class_id: str, depth: int = 0) -> str | None:
        node = graph.get_node(class_id)
        if node is None or depth > 8:
            return None
        own = f"{class_id.rsplit(':', 2)[0]}:{class_id.rsplit(':', 2)[1]}.__init__:{NodeKind.METHOD}"
        if graph.get_node(own) is not None:
            return own
        for e in graph.get_edges(edge_type=EdgeType.EXTENDS, source_id=class_id):
            found = init_of(e.target_id, depth + 1)
            if found:
                return found
        return None

    out = set()
    for e in graph.get_edges(edge_type=EdgeType.CALLS):
        if (e.metadata or {}).get("resolution_tier") in exclude:
            continue
        target = e.target_id
        if target.endswith(f":{NodeKind.CLASS}"):
            target = init_of(target)
            if target is None:
                continue
        a, b = name(e.source_id), name(target)
        if a and b:
            out.add((a, b))
    return out


def _in_program(name: str, modules: set[str]) -> bool:
    """The benchmark scores edges between the case's own modules; builtins and stdlib are out of scope."""
    return any(name == m or name.startswith(m + ".") for m in modules)


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    ap.add_argument("--bench", required=True, help="the micro-benchmark's snippets/ directory")
    ap.add_argument("--out", help="write per-case rows (JSON)")
    ap.add_argument("--exclude-tier", action="append", default=[], help="leave out CALLS edges of this tier")
    args = ap.parse_args()
    logging.disable(logging.WARNING)
    os.environ.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
    os.environ.pop("GCP_CREDENTIALS_JSON", None)

    bench = Path(args.bench).resolve()
    exclude = frozenset(args.exclude_tier)
    tp, fp, fn = Counter(), Counter(), Counter()
    rows = []
    with tempfile.TemporaryDirectory(prefix="pycg-micro-") as tmp:
        for cg in sorted(bench.glob("*/*/callgraph.json")):
            case = cg.parent
            category = case.parent.name
            truth_raw = json.loads(cg.read_text())
            modules = {_module(str(p.relative_to(case))) for p in case.rglob("*.py")}
            truth = {(a, b) for a, bs in truth_raw.items() for b in bs if _in_program(a, modules) and _in_program(b, modules)}
            try:
                pred = {
                    (a, b)
                    for a, b in _edges(_build(case, Path(tmp) / "case"), exclude)
                    if _in_program(a, modules) and _in_program(b, modules)
                }
            except Exception as exc:  # noqa: BLE001 - a case the pipeline cannot build counts as all-missed
                pred = set()
                rows.append({"case": f"{category}/{case.name}", "error": f"{type(exc).__name__}: {exc}"[:200]})
            tp[category] += len(truth & pred)
            fp[category] += len(pred - truth)
            fn[category] += len(truth - pred)
            rows.append(
                {"case": f"{category}/{case.name}", "tp": sorted(truth & pred), "fp": sorted(pred - truth), "fn": sorted(truth - pred)}
            )

    def pr(t: int, f: int, n: int) -> str:
        p = t / (t + f) if t + f else 1.0
        r = t / (t + n) if t + n else 1.0
        return f"P {p:.3f}  R {r:.3f}  (tp {t}, fp {f}, fn {n})"

    print(f"PyCG micro-benchmark, in-program edges, {len(rows)} cases")
    print(f"  ALL        {pr(sum(tp.values()), sum(fp.values()), sum(fn.values()))}")
    for cat in sorted(set(tp) | set(fp) | set(fn)):
        print(f"  {cat:12s} {pr(tp[cat], fp[cat], fn[cat])}")
    if args.out:
        tmp_out = args.out + ".tmp"
        with open(tmp_out, "w", encoding="utf-8") as f:
            json.dump(rows, f, indent=1)
        os.replace(tmp_out, args.out)


if __name__ == "__main__":
    main()
