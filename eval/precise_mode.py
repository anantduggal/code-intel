"""Grade precise mode (`code-intel build --scip`). On Python, two graders that are neither pyright nor Jedi
(scip-python is built on pyright, and a grader must stay independent of what it grades); in any language, a report of
what one index changes in one repository's graph (`index`).

PyCG micro-benchmark: 696 small programs whose call graphs were written by hand and checked by running them
(vitsalis/PyCG at 855432172f91, Apache-2.0):

    git clone https://github.com/vitsalis/PyCG /tmp/PyCG && git -C /tmp/PyCG checkout 855432172f91
    npm install -g @sourcegraph/scip-python                      # MIT
    uv run python eval/precise_mode.py pycg --bench /tmp/PyCG/evaluation/micro-benchmark/snippets --out pycg.json

Human labels (eval/labels): the three labelled repositories, at the labels' commits, side by side in one folder:

    git clone -q --depth 1 --branch 8.1.8 https://github.com/pallets/click /tmp/src/click
    git clone -q --depth 1 --branch v13.9.4 https://github.com/Textualize/rich /tmp/src/rich
    git worktree add /tmp/src/code-intel d5d1d2c
    uv run python eval/precise_mode.py labels --src /tmp/src --out labels.json

Each case or repository is indexed with scip-python (`--scip-python`, default `scip-python`; e.g. `"node
/path/to/scip-python/index.js"`), its graph built with code-intel's language phases in-process, and scored three or
four ways: tree-sitter alone (`ts`), scip-python alone (`scip`), their union, and precise mode itself (`overlay`:
`apply_scip_overlay` on the tree-sitter graph, the code path of `build --scip`). A repository laid out under `src/`
gets a `pyrightconfig.json` naming it, without which scip-python cannot resolve the package's own imports (click: 484
call edges instead of 1,720).

Any language (`index`): the graph of every installed plug-in, then the overlay, as `build --scip` runs it. It reports
the timings, the coverage and the outcomes; the added edges by cause; every replaced edge with its source line; and a
seeded sample of new pairs, each to be checked by reading the source. Java, with a scip-java index made at the
repository root (its Maven or Gradle integration, or its javac plug-in over the sources):

    uv run python eval/precise_mode.py index --repo commons-lang --scip index.scip --out commons-lang.json

Agreement with javac before and after is the Java oracle's score (eval/oracle/java_scip.py) of a build without and with
the index. It is not independent: scip-java is javac, and the overlay takes its answers:

    code-intel build --repo commons-lang --db plain/graph.db
    code-intel build --repo commons-lang --db precise/graph.db --scip index.scip
    uv run python -m eval.oracle.java_scip --index index.scip --repo commons-lang --graph plain
    uv run python -m eval.oracle.java_scip --index index.scip --repo commons-lang --graph precise

Naming, PyCG's micro-benchmark rules: module = path without .py, '/' -> '.', '.__init__' dropped; a definition is
module + its enclosing classes and functions + its name; a call to class C is C.__init__ when C defines one; calls in
a class body or at top level belong to the module. The label sheets name symbols `module:Qualified.name` and a call to
a class targets the class, as code-intel's graph does.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path
from typing import TYPE_CHECKING

from code_intel.scip.decode import (
    descriptor_class,
    descriptor_name,
    is_local,
    load_index,
)

if TYPE_CHECKING:
    from code_intel.graph import KnowledgeGraph
    from code_intel.scip.overlay import OverlayStats

LABELS = Path(__file__).resolve().parent / "labels"
LABEL_REPOS = ("click", "rich", "code-intel")
_CALL = re.compile(r"\s*\(")
_DECORATOR = re.compile(r"@\s*[\w.]*$")
_DEF = re.compile(r"\b(?:def|class)\s+$")  # a (re)definition an indexer records as a reference: not a call
# scratch repositories for the cases are made with git, which must not read the user's configuration or templates
_GIT_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def mod_of(rel: str) -> str:
    return rel.removesuffix(".py").replace("/", ".").removesuffix(".__init__")


# -- scip-python alone ---------------------------------------------------------------------------------------------


def scip_call_edges(
    index_path: Path, root: Path, *, sep: str = ".", class_calls: str = "init", refs: set[tuple[str, str]] | None = None
) -> tuple[set[tuple[str, str]], Counter]:
    """The index's own call graph, by its own definitions (nested functions included). ``sep`` joins module and
    qualified name ('.' PyCG, ':' the label sheets); ``class_calls`` 'init' names a call to C ``C.__init__`` (PyCG),
    'class' names it C; ``refs``, when given, collects every non-definition use (a value reference counts there)."""
    idx = load_index(index_path)
    notes: Counter = Counter()
    defs: dict[str, tuple[str, str, str, tuple | None]] = {}  # symbol -> (path, kind, name, enclosing range)
    def_line: dict[str, int] = {}
    for doc in idx.documents:
        for o in doc.occurrences:
            if o.is_definition and o.symbol and not is_local(o.symbol) and o.symbol not in defs:
                kind = descriptor_class(o.symbol)
                if kind in ("method", "type"):
                    defs[o.symbol] = (doc.path, kind, descriptor_name(o.symbol), o.enclosing)
                    def_line[o.symbol] = o.line
    by_path: dict[str, list[tuple[tuple, str]]] = defaultdict(list)
    for sym, (path, _kind, _name, enc) in defs.items():
        if enc is not None:
            by_path[path].append((enc, sym))

    def chain(sym: str) -> list[str]:
        """The definitions around a definition, outermost first, then itself."""
        path, _kind, name, enc = defs[sym]
        outer = []
        if enc is not None:
            for (sl, sc, el, ec), other in by_path[path]:
                if other != sym and (sl, sc) <= (enc[0], enc[1]) and (enc[2], enc[3]) <= (el, ec) and (sl, sc, el, ec) != tuple(enc):
                    outer.append(((el - sl, ec - sc), other))
        outer.sort(key=lambda t: t[0], reverse=True)
        return [defs[o][2] for _size, o in outer] + [name]

    names = {sym: mod_of(defs[sym][0]) + sep + ".".join(chain(sym)) for sym in defs}
    inits = {sym: s2 for sym in defs if defs[sym][1] == "type" for s2 in defs if defs[s2][2] == "__init__" and s2.startswith(sym)}

    def caller_of(path: str, line: int, col: int) -> str:
        best = None
        for (sl, sc, el, ec), sym in by_path[path]:
            # a definition's range starts at its decorators, but they run in the scope around it
            if defs[sym][1] == "method" and (sl, sc) <= (line, col) <= (el, ec) and def_line[sym] <= line:
                size = (el - sl, ec - sc)
                if best is None or size < best[0]:
                    best = (size, sym)
        return names[best[1]] if best else mod_of(path)

    edges: set[tuple[str, str]] = set()
    for doc in idx.documents:
        try:
            lines = (root / doc.path).read_text(errors="replace").splitlines()
        except OSError:
            notes["document_missing"] += 1
            continue
        for o in doc.occurrences:
            if o.is_definition or not o.symbol or is_local(o.symbol) or o.symbol not in defs:
                continue
            if refs is not None:
                refs.add((caller_of(doc.path, o.line, o.col), names[o.symbol]))
            text = lines[o.line] if o.line < len(lines) else ""
            after = text[o.end_col :] + "\n" + "\n".join(lines[o.line + 1 : o.line + 3])
            before = text[: o.col]
            if _DEF.search(before) or not (_CALL.match(after) or (_DECORATOR.search(before) and not after.startswith("."))):
                continue
            sym = o.symbol
            if defs[sym][1] == "type" and class_calls == "init":
                if sym not in inits:
                    notes["class_call_without_init"] += 1
                    continue
                target = names[inits[sym]]
            else:
                target = names[sym]
            edges.add((caller_of(doc.path, o.line, o.col), target))
    return edges, notes


# -- code-intel's graph, alone and with the overlay ---------------------------------------------------------------


def graph(root: Path) -> KnowledgeGraph:
    """The language phases' graph of ``root``: files, symbols, imports and the plug-ins' calls."""
    from pipeline.call_tracer import trace_calls
    from pipeline.file_walker import DEFAULT_EXTENSIONS, walk_repo
    from pipeline.import_resolver import resolve_imports
    from pipeline.parser import parse_repo

    g = walk_repo(root, extensions=frozenset(DEFAULT_EXTENSIONS))
    g, symtab = parse_repo(g, root)
    g = resolve_imports(g, symtab, root)
    return trace_calls(g, symtab, root)


def precise_graph(root: Path, index: Path) -> tuple[KnowledgeGraph, OverlayStats]:
    """:func:`graph` with precise mode's overlay of ``index`` laid over it, and the overlay's stats."""
    from code_intel.scip.overlay import apply_scip_overlay

    g = graph(root)
    return g, apply_scip_overlay(g, index, root)


def languages_graph(root: Path) -> KnowledgeGraph:
    """The language phases' graph of ``root`` through every installed plug-in (Java, Go, Rust ...), as a build makes
    it before precise mode's overlay."""
    from pipeline.build import build_languages, legacy_plans
    from pipeline.languages import load_plugins

    return build_languages(legacy_plans(root, None, load_plugins(), disabled=set())).graph


# -- any language: what the overlay does to a repository's graph ---------------------------------------------------


def run_index(a: argparse.Namespace) -> dict:
    """Lay one SCIP index over one repository's graph and report what changed, by cause.

    Added edges are split by why the plug-in did not have them: the pair was already linked at another line (a plug-in
    that writes one edge per caller and callee), the plug-in linked that call from another caller (a caller
    convention), or the pair is new (by caller and callee kind). Replaced edges are listed with their source line, and
    a seeded sample of new pairs too, so each can be checked by reading the source."""
    import random

    from code_intel.constants import EdgeType
    from code_intel.scip.overlay import apply_scip_overlay

    root: Path = a.repo.resolve()
    t0 = time.perf_counter()
    g = languages_graph(root)
    t1 = time.perf_counter()
    index = load_index(a.scip)
    t2 = time.perf_counter()
    plain = list(g.get_edges(edge_type=EdgeType.CALLS))
    stats = apply_scip_overlay(g, index, root)
    t3 = time.perf_counter()
    after = list(g.get_edges(edge_type=EdgeType.CALLS))
    lines: dict[str, list[str]] = {}

    def where(e) -> dict:
        n = g.get_node(e.source_id)
        path = n.file_path if n is not None else ""
        line = (e.metadata or {}).get("call_line") or 0
        if path not in lines:
            try:
                lines[path] = (root / path).read_text(errors="replace").splitlines()
            except OSError:
                lines[path] = []
        text = lines[path][line - 1].strip() if 0 < line <= len(lines[path]) else ""
        return {"caller": e.source_id, "callee": e.target_id, "at": f"{path}:{line}", "source": text}

    def kind(node_id: str) -> str:
        n = g.get_node(node_id)
        return n.kind.name if n is not None else "?"

    old = {id(e) for e in plain}
    pairs = {(e.source_id, e.target_id) for e in plain}
    site_callers: dict[tuple[str, int, str], str] = {}
    for e in plain:
        n = g.get_node(e.source_id)
        if n is not None:
            site_callers.setdefault((n.file_path, (e.metadata or {}).get("call_line") or 0, e.target_id), e.source_id)
    added = [e for e in after if id(e) not in old]
    causes: Counter = Counter()
    new_pairs = []
    for e in added:
        n = g.get_node(e.source_id)
        key = (n.file_path if n is not None else "", (e.metadata or {}).get("call_line") or 0, e.target_id)
        if (e.source_id, e.target_id) in pairs:
            causes["pair linked at another line"] += 1
        elif key in site_callers and site_callers[key] != e.source_id:
            causes[f"call linked from another caller ({kind(site_callers[key])} in the plug-in)"] += 1
        else:
            causes[f"new pair {kind(e.source_id)} -> {kind(e.target_id)}"] += 1
            new_pairs.append(e)
    now = {id(e) for e in after}
    replaced = [e for e in plain if id(e) not in now]
    # a plug-in that writes one edge per caller and callee (`sites`) must still have one per pair afterwards
    pairwise = {(e.source_id, e.target_id) for e in plain if "sites" in (e.metadata or {})}
    pairwise_files = {g.get_node(src).file_path for src, _t in pairwise if g.get_node(src) is not None}
    per_pair: Counter = Counter(
        (e.source_id, e.target_id) for e in after if (n := g.get_node(e.source_id)) is not None and n.file_path in pairwise_files
    )
    sample = sorted(random.Random(a.seed).sample(new_pairs, min(a.sample, len(new_pairs))), key=lambda e: where(e)["at"])
    report = {
        "repo": root.name,
        "index": {"tool": f"{index.tool} {index.version}".strip(), "documents": len(index.documents)},
        "seconds": {"graph": round(t1 - t0, 2), "read_index": round(t2 - t1, 2), "overlay": round(t3 - t2, 2)},
        "overlay": stats.summary(),
        "outcomes": {
            k: getattr(stats, k, None)
            for k in ("call_sites", "confirmed", "added", "replaced", "kept", "unmapped_callee", "implicit_constructor")
        },
        "coverage": {"covered": stats.covered, "expected": stats.files_expected, "stale": len(stats.stale)},
        "calls_edges": {"plain": len(plain), "precise": len(after), "added": len(added), "replaced": len(replaced)},
        "added_by_cause": dict(causes.most_common()),
        "pairs_with_more_than_one_edge": sum(1 for c in per_pair.values() if c > 1),
        "replaced_edges": [where(e) for e in replaced],
        "sample_of_new_pairs": [where(e) for e in sample],
    }
    print(stats.summary())
    print("seconds:", report["seconds"], "| added by cause:", report["added_by_cause"])
    print("pairs with more than one edge (one-edge-per-pair plug-ins):", report["pairs_with_more_than_one_edge"])
    return report


def pycg_names(g) -> tuple[set[tuple[str, str]], set[str]]:
    """The graph's CALLS edges in PyCG's names, and the names the graph can hold."""
    from code_intel.constants import EdgeType, NodeKind

    def name(nid: str, as_target: bool) -> str | None:
        n = g.get_node(nid)
        if n is None:
            return None
        mod = mod_of(n.file_path)
        if n.kind == NodeKind.FILE:
            return None if as_target else mod
        qual = nid.rsplit(":", 2)[1]
        if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD):
            return f"{mod}.{qual}"
        if n.kind == NodeKind.CLASS:
            if not as_target:
                return mod  # a class body's calls belong to the module
            init = g.get_node(f"{n.file_path}:{qual}.__init__:{NodeKind.METHOD}")
            return f"{mod}.{qual}.__init__" if init is not None else None
        return None

    edges = set()
    for e in g.get_edges(edge_type=EdgeType.CALLS):
        s, t = name(e.source_id, False), name(e.target_id, True)
        if s and t:
            edges.add((s, t))
    nameable = {mod_of(n.file_path) for n in g.iter_nodes() if n.kind == NodeKind.FILE}
    nameable |= {
        f"{mod_of(n.file_path)}.{n.id.rsplit(':', 2)[1]}" for n in g.iter_nodes() if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD)
    }
    return edges, nameable


def label_names(g) -> set[tuple[str, str]]:
    """The graph's CALLS edges in the label sheets' names (`module:Qualified.name`, a file as its module)."""
    from code_intel.constants import EdgeType, NodeKind

    def name(nid: str) -> str | None:
        n = g.get_node(nid)
        if n is None:
            return None
        return mod_of(n.file_path) if n.kind == NodeKind.FILE else f"{mod_of(n.file_path)}:{nid.rsplit(':', 2)[1]}"

    out = set()
    for e in g.get_edges(edge_type=EdgeType.CALLS):
        s, t = name(e.source_id), name(e.target_id)
        if s and t:
            out.add((s, t))
    return out


def index_with_scip_python(root: Path, out: Path, scip_python: str, project: str, timeout: int) -> float:
    """Index ``root`` into ``out``; returns seconds. The environment list is empty: only the code's own symbols
    count here, and listing installed packages would make the run depend on the machine."""
    env_json = out.with_suffix(".env.json")
    env_json.write_text("[]")
    if (root / "src").is_dir() and not (root / "pyrightconfig.json").exists():
        (root / "pyrightconfig.json").write_text('{"extraPaths": ["src"]}\n')
        print(f"  {root.name}: wrote pyrightconfig.json (src layout)", file=sys.stderr)
    t0 = time.time()
    r = subprocess.run(
        [
            *shlex.split(scip_python),
            "index",
            "--project-name",
            project,
            "--project-version",
            "0",
            "--environment",
            str(env_json),
            "--output",
            str(out),
            "--quiet",
        ],
        cwd=root,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    if r.returncode:
        raise RuntimeError(f"scip-python failed on {root}: {r.stderr[-400:]}")
    return time.time() - t0


# -- the two graders ------------------------------------------------------------------------------------------------


def run_pycg(a: argparse.Namespace) -> dict:
    cases = sorted(p.parent for p in a.bench.glob("*/*/callgraph.json"))
    if a.only:
        cases = [c for c in cases if f"{c.parent.name}/{c.name}".startswith(a.only)]
    if not cases:
        raise SystemExit(f"no cases under {a.bench} (expected <category>/<case>/callgraph.json)")
    scratch = a.scratch or Path(os.environ.get("TMPDIR", "/tmp")) / "precise-mode-pycg"
    scratch.mkdir(parents=True, exist_ok=True)
    labels = ("ts", "scip", "union", "overlay")
    per_case, stale, overlay_s, scip_s, t0 = [], [], [], 0.0, time.time()
    for case in cases:
        cat, cname = case.parent.name, case.name
        work = scratch / f"{cat}__{cname}"
        if work.exists():
            shutil.rmtree(work)
        shutil.copytree(case, work, ignore=shutil.ignore_patterns("callgraph.json", "README.md"))
        env = dict(os.environ, **_GIT_ENV)
        subprocess.run(["git", "init", "-q", "--template=", str(work)], check=True, env=env)
        subprocess.run(["git", "-C", str(work), "add", "-A"], check=True, env=env)
        tops = {mod_of(str(p.relative_to(work))).split(".")[0] for p in work.rglob("*.py")}
        truth = {(s, t) for s, ts in json.loads((case / "callgraph.json").read_text()).items() for t in ts}

        def inside(n: str, tops: set[str] = tops) -> bool:  # an edge between two of the program's own definitions
            return not n.startswith("<") and n.split(".")[0] in tops

        truth = {(s, t) for s, t in truth if inside(s) and inside(t)}
        row: dict = {"category": cat, "case": cname, "truth": len(truth), "error": None}
        sets: dict[str, set] = {k: set() for k in labels}
        try:
            scip_s += index_with_scip_python(work, work / "index.scip", a.scip_python, "bench", 300)
            sets["scip"], notes = scip_call_edges(work / "index.scip", work)
            row["notes"] = dict(notes)
        except Exception as exc:  # noqa: BLE001 (a case scip-python cannot index still scores tree-sitter)
            row["error"] = f"scip: {type(exc).__name__}: {exc}"
        try:
            g = graph(work)
            sets["ts"], nameable = pycg_names(g)
            if (work / "index.scip").exists():
                g, stats = precise_graph(work, work / "index.scip")
                sets["overlay"] = pycg_names(g)[0]
                stale += [f"{cat}/{cname}/{p}" for p in stats.stale]
                overlay_s.append(stats.seconds)
            else:
                sets["overlay"] = set(sets["ts"])
            row["fn_nameable_ts"] = sum(1 for s, t in truth - sets["ts"] if s in nameable and t in nameable)
        except Exception as exc:  # noqa: BLE001 (recorded per case; one broken case must not stop the run)
            row["error"] = (row["error"] or "") + f" graph: {type(exc).__name__}: {exc}"
        sets["union"] = sets["ts"] | sets["scip"]
        for k in labels:
            edges = {e for e in sets[k] if inside(e[0]) and inside(e[1])}
            row[k] = {"tp": sorted(edges & truth), "fp": sorted(edges - truth), "fn": sorted(truth - edges)}
        per_case.append(row)
        if not a.keep:
            shutil.rmtree(work)
    summary = {}
    for k in labels:
        by_cat: dict[str, Counter] = defaultdict(Counter)
        for row in per_case:
            c = by_cat[row["category"]]
            c["truth"] += row["truth"]
            c["tp"] += len(row[k]["tp"])
            c["fp"] += len(row[k]["fp"])
            c["exact"] += not row[k]["fp"] and not row[k]["fn"]
            c["cases"] += 1
        tot = sum(by_cat.values(), Counter())
        summary[k] = {
            "precision": round(tot["tp"] / (tot["tp"] + tot["fp"]), 4) if tot["tp"] + tot["fp"] else None,
            "recall": round(tot["tp"] / tot["truth"], 4) if tot["truth"] else None,
            **tot,
            "by_category": {c: dict(v) for c, v in sorted(by_cat.items())},
        }
    for k in labels:
        s = summary[k]
        print(
            f"{k:8s} P {s['precision']}  R {s['recall']}  tp {s['tp']}  fp {s['fp']}  truth {s['truth']}  exact {s['exact']}/{s['cases']}"
        )
    print(
        f"cases {len(per_case)}, errors {sum(1 for r in per_case if r['error'])}, {time.time() - t0:.0f} s "
        f"(scip-python {scip_s:.0f} s); overlay: stale documents {len(stale)}, {sum(overlay_s):.2f} s in all"
    )
    return {"summary": summary, "stale_documents": stale, "per_case": per_case}


def _rows(path: Path) -> list[dict[str, str]]:
    with open(path, encoding="utf-8") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def run_labels(a: argparse.Namespace) -> dict:
    report = {}
    for repo in a.repos.split(","):
        root = a.src / repo
        index = a.src / f"{repo}.scip"
        scip_s = index_with_scip_python(root, index, a.scip_python, repo, 1800)
        refs: set[tuple[str, str]] = set()
        scip, _notes = scip_call_edges(index, root, sep=":", class_calls="class", refs=refs)
        t0 = time.time()
        ts = label_names(graph(root))
        ts_s = time.time() - t0
        g, stats = precise_graph(root, index)
        overlay = label_names(g)
        sets = {"ts": ts, "scip": scip, "overlay": overlay, "scip_reference": refs}
        callers: dict[str, dict[str, set]] = {k: defaultdict(set) for k in sets}
        for k, edges in sets.items():
            for s, t in edges:
                if s != t:
                    callers[k][t].add(s)
        out: dict = {
            "seconds": {"scip_python": round(scip_s, 1), "graph": round(ts_s, 1), "overlay": round(stats.seconds, 2)},
            "overlay": stats.summary(),
            "edges": {
                "ts": len(ts),
                "scip": len(scip),
                "overlay": len(overlay),
                "overlay_minus_ts": len(overlay - ts),
                "ts_minus_overlay": len(ts - overlay),
            },
        }
        alive: Counter = Counter()
        for row in _rows(LABELS / f"{repo}-dead.tsv"):
            if row["label"] == "alive":  # the tool called it dead and a human found its use
                alive[(row["reason"], "rows")] += 1
                for k in sets:
                    alive[(row["reason"], f"has_{k}")] += bool(callers[k][row["symbol_id"]])
        out["dead_rows_labelled_alive"] = {f"{r}/{k}": v for (r, k), v in sorted(alive.items())}
        for sheet in ("fuzzy", "receiver"):
            c: Counter = Counter()
            for row in _rows(LABELS / f"{repo}-calls-{sheet}.tsv"):
                e = (row["caller"], row["callee"])
                c[(row["label"], "rows")] += 1
                for k in ("ts", "scip", "overlay"):
                    c[(row["label"], f"in_{k}")] += e in sets[k]
            out[f"calls_{sheet}"] = {f"{w}/{k}": v for (w, k), v in sorted(c.items())}
        report[repo] = out
        print(repo, out["overlay"])
    tot: Counter = Counter()
    for out in report.values():
        tot.update({k: v for k, v in out["dead_rows_labelled_alive"].items() if k.startswith("in_repo_call/")})
        tot.update({f"receiver/{k}": v for k, v in out["calls_receiver"].items() if k.startswith("correct/")})
    print(
        "dead rows labelled alive by an in-repo call, with a caller:",
        {k.split("/", 1)[1]: v for k, v in sorted(tot.items()) if k.startswith("in_repo_call/")},
    )
    print("receiver edges labelled correct, found:", {k.split("/", 2)[2]: v for k, v in sorted(tot.items()) if k.startswith("receiver/")})
    return report


def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="grader", required=True)
    p = sub.add_parser("pycg", help="the PyCG micro-benchmark")
    p.add_argument("--bench", type=Path, required=True, help="PyCG's evaluation/micro-benchmark/snippets")
    p.add_argument("--scratch", type=Path, help="where each case is copied and indexed (default: $TMPDIR)")
    p.add_argument("--only", default="", help="a category or category/case prefix")
    p.add_argument("--keep", action="store_true", help="keep each case's scratch copy and index")
    q = sub.add_parser("labels", help="the human labels in eval/labels")
    q.add_argument("--src", type=Path, required=True, help="a folder holding click/, rich/ and code-intel/")
    q.add_argument("--repos", default=",".join(LABEL_REPOS))
    for x in (p, q):
        x.add_argument("--scip-python", default="scip-python", help="the indexer's command line")
    r = sub.add_parser("index", help="any language: what one index does to one repository's graph, by cause")
    r.add_argument("--repo", type=Path, required=True, help="the repository root the index was built at")
    r.add_argument("--scip", type=Path, required=True, help="the SCIP index")
    r.add_argument("--sample", type=int, default=30, help="new pairs to list for checking by reading the source")
    r.add_argument("--seed", type=int, default=0)
    for x in (p, q, r):
        x.add_argument("--out", type=Path, required=True, help="JSON report")
    a = ap.parse_args()
    logging.disable(logging.WARNING)
    report = {"pycg": run_pycg, "labels": run_labels, "index": run_index}[a.grader](a)
    a.out.write_text(json.dumps(report, indent=1))


if __name__ == "__main__":
    main()
