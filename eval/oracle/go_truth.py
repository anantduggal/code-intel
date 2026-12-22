"""Score a graph's Go CALLS against golang.org/x/tools callgraph output (the Go CALLS oracle).

Truth files, made with the Go toolchain (callgraph -algo=static|vta -format='{{.Caller}}\\t{{.Callee}}\\t{{.Filename}}:{{.Line}}:{{.Column}}\\t{{.Dynamic}}'):
    static.tsv   static calls only (sound for direct function and concrete-method calls)
    vta.tsv      adds interface and function-value dispatch (marked dynamic)

Only edges whose caller and callee are both in the module are scored; stdlib and dependency edges are dropped.
Names are normalised to ``<import path>.<Func>`` / ``<import path>.<Type>.<Method>``: closures (``F$1``) fold into
their enclosing function, generic instantiations drop their ``[...]``, package initialisers (``pkg.init``) are
reported apart (code-intel attributes package-level calls to the File node). Pairs are compared, not call sites.

    python -m eval.oracle.go_truth --graph OUT_DIR --truth FIXTURE_DIR [--json]
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

_METHOD = re.compile(r"^\(\*?(?P<pkg>.+)\.(?P<type>[^.()]+)\)\.(?P<name>[^.]+)$")


def module_path(fixture: Path) -> str:
    m = re.search(r"^module\s+(\S+)", (fixture / "go.mod").read_text(), re.M)
    if not m:
        raise SystemExit(f"no module line in {fixture / 'go.mod'}")
    return m.group(1)


def strip_type_args(name: str) -> str:
    """``pkg.F[[]int]`` -> ``pkg.F``: drop bracketed type arguments, innermost first, until none are left."""
    prev = None
    while prev != name:
        prev, name = name, re.sub(r"\[[^\[\]]*\]", "", name)
    return name


def normalise(name: str) -> str:
    """Callgraph function name -> scoring key."""
    name = strip_type_args(name)
    name = re.sub(r"(\$\d+)+$", "", name)  # closures
    name = re.sub(r"\$bound$|\$thunk$", "", name)
    m = _METHOD.match(name)
    if m:
        return f"{m['pkg']}.{m['type']}.{m['name']}"
    return name


def in_module(key: str, module: str) -> bool:
    return key == module or key.startswith((module + ".", module + "/"))


def load_truth(path: Path, module: str, *, static_only: bool = False) -> tuple[set[tuple[str, str]], Counter]:
    """Module-internal (caller, callee) pairs; ``static_only`` keeps call sites the tool marks static."""
    pairs: set[tuple[str, str]] = set()
    notes: Counter = Counter()
    for line in path.read_text(errors="replace").splitlines():
        cols = line.split("\t")
        if len(cols) < 2:
            continue
        if static_only and len(cols) > 3 and cols[3].strip() != "static":
            continue
        if re.search(r"\$\d+$", cols[1].strip()):  # a call to a closure: not a graph symbol
            notes["closure_callee"] += 1
            continue
        caller, callee = normalise(cols[0]), normalise(cols[1])
        if not (in_module(caller, module) and in_module(callee, module)):
            continue
        if re.search(r"\.init(#\d+)?$", caller) and caller.rsplit(".", 1)[-1].startswith("init"):
            notes["package_init_caller"] += 1
            if not re.search(r"\.init#\d+$", caller):
                continue
            caller = re.sub(r"#\d+$", "", caller)
        if cols[2:3] and "_test.go:" in cols[2]:
            notes["test_file_sites"] += 1
        pairs.add((caller, callee))
    return pairs, notes


def graph_key(node) -> str | None:
    q = node.qualified_name or ""
    if ":" not in q:
        return None
    pkg, rest = q.split(":", 1)
    return f"{pkg}.{rest}"


def load_pred(graph_dir: Path, module: str) -> tuple[set[tuple[str, str]], Counter]:
    from code_intel.graph_diff import load_graph

    g = load_graph(graph_dir)
    pairs: set[tuple[str, str]] = set()
    tiers: Counter = Counter()
    for e in g.iter_edges():
        if str(e.type) != "CALLS" or (e.metadata or {}).get("language") != "go":
            continue
        s, t = g.get_node(e.source_id), g.get_node(e.target_id)
        if s is None or t is None:
            continue
        if s.is_test or s.file_path.endswith("_test.go"):  # the truth is built without -test
            tiers["test_caller"] += 1
            continue
        sk, tk = graph_key(s), graph_key(t)
        if sk is None or tk is None:  # File-node caller: package-level initialisation
            tiers["file_caller"] += 1
            continue
        if in_module(sk, module) and in_module(tk, module):
            pairs.add((sk, tk))
            tiers[(e.metadata or {}).get("resolution_tier", "?")] += 1
    return pairs, tiers


def score(pred: set, truth: set) -> dict:
    hit = pred & truth
    return {
        "truth": len(truth),
        "pred": len(pred),
        "hit": len(hit),
        "precision": round(len(hit) / len(pred), 4) if pred else None,
        "recall": round(len(hit) / len(truth), 4) if truth else None,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--graph", required=True, type=Path)
    ap.add_argument("--truth", required=True, type=Path, help="fixture dir holding go.mod, static.tsv, vta.tsv")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--samples", type=int, default=0, help="print N missed and N extra pairs per truth file")
    args = ap.parse_args(argv)
    module = module_path(args.truth)
    pred, tiers = load_pred(args.graph, module)
    report = {"module": module, "pred_tiers": dict(tiers)}
    static_f, vta_f = args.truth / "static.tsv", args.truth / "vta.tsv"
    static, n1 = load_truth(static_f, module) if static_f.exists() else (set(), Counter())
    vta_static, n2 = load_truth(vta_f, module, static_only=True) if vta_f.exists() else (set(), Counter())
    vta_all, n3 = load_truth(vta_f, module) if vta_f.exists() else (set(), Counter())
    # The static algorithm reports no closure callers; vta does, and marks each site static or dynamic.
    truths = {
        "static_sites": (static | vta_static, n1 + n2),  # recall target: every statically dispatched call
        "all": (static | vta_all, n1 + n3),  # precision target: anything the toolchain says can be called
    }
    for kind, (truth, notes) in truths.items():
        report[kind] = {**score(pred, truth), "notes": dict(notes)}
        if args.samples:
            report[kind]["missed"] = sorted(truth - pred)[: args.samples]
            report[kind]["extra"] = sorted(pred - truth)[: args.samples]
    report["bar"] = {"recall_static_sites": report["static_sites"]["recall"], "precision_all": report["all"]["precision"]}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"module {module}  pred pairs {len(pred)}  tiers {dict(tiers)}")
        for kind in ("static_sites", "all"):
            if kind in report:
                r = report[kind]
                print(f"  vs {kind:12s} truth {r['truth']:4d}  hit {r['hit']:4d}  precision {r['precision']}  recall {r['recall']}  {r['notes']}")
                for k in ("missed", "extra"):
                    for p in r.get(k, []):
                        print(f"      {k}: {p[0]} -> {p[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
