"""Grade Rust dead code against rustc's own `dead_code` lint (decision 0060).

rustc decides reachability itself, from the crate's entry point, its public interface, trait impls and items marked
for foreign code. Its `dead_code` warnings are therefore an oracle that never reads the graph. Two details make
the warnings a complete truth:
- `--force-warn dead_code` overrides `#[allow(dead_code)]`, so items the maintainers silenced are reported too;
- each target is checked in its own cargo invocation, libraries and binaries in test mode. code-intel counts tests
  as callers, and the test build of a target is the one that sees them. In one `cargo check --all-targets` run,
  cargo prints a warning once even when the normal and the test build of a target both raise it: the test build
  then looks silent.

    python -m eval.rustc_dead_code collect --repo <repo> --out rustc.jsonl      # runs cargo check, offline
    python -m eval.rustc_dead_code score --messages rustc.jsonl --graph <out>   # the graph code-intel built
    python -m eval.rustc_dead_code plant --repo <repo> --dest <copy>            # planted dead code (decision 0007)

Verdicts for each function or method code-intel calls dead (the confirmed tier):
- dead: rustc warns it;
- unsure: rustc does not, and the symbol is behind a cfg other than `cfg(test)`, so this build never compiled it;
- alive: anything else, a false positive.

Precision is dead / (dead + alive). Recall is the share of rustc's dead functions and methods that code-intel calls
dead. With `--plants`, the share of the confirmed plants it finds is reported as well.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

_LIB_KINDS = {"lib", "rlib", "dylib", "cdylib", "staticlib", "proc-macro"}
_TEST_GATE = re.compile(r"cfg\s*\(\s*test\s*\)")


def _select(kind: str, name: str) -> list[str] | None:
    if kind in _LIB_KINDS:
        return ["--lib", "--profile", "test"]
    return {
        "bin": ["--bin", name, "--profile", "test"],
        "test": ["--test", name],
        "example": ["--example", name],
        "bench": ["--bench", name],
    }.get(kind)


def collect(repo: Path, out: Path, *, cargo: str = "cargo", jobs: int = 2) -> dict:
    """One `cargo check` per workspace target; keep that target's dead_code warnings (primary spans)."""
    env = dict(os.environ)
    env["RUSTFLAGS"] = f"{env.get('RUSTFLAGS', '')} --force-warn dead_code".strip()
    meta = json.loads(
        subprocess.run(
            [cargo, "metadata", "--offline", "--no-deps", "--format-version", "1"],
            cwd=repo,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    )
    stats: Counter = Counter()
    failed: list[str] = []
    tmp = out.with_name(out.name + ".tmp")
    with tmp.open("w") as fh:
        for pkg in meta["packages"]:
            for target in pkg["targets"]:
                kind = target["kind"][0]
                sel = _select(kind, target["name"])
                if sel is None:
                    continue
                proc = subprocess.run(
                    [cargo, "check", "--offline", "-p", pkg["name"], *sel, "-j", str(jobs), "--message-format=json"],
                    cwd=repo,
                    env=env,
                    capture_output=True,
                    text=True,
                    check=False,
                )  # a target that fails to build is reported, not fatal
                label = f"{pkg['name']} {kind} {target['name']}"
                if proc.returncode != 0:
                    failed.append(f"{label}: {proc.stderr.strip().splitlines()[-1:]}")
                    continue
                units = 0
                for line in proc.stdout.splitlines():
                    if not line.startswith("{"):
                        continue
                    o = json.loads(line)
                    mine = (
                        o.get("package_id") == pkg["id"]
                        and (o.get("target") or {}).get("name") == target["name"]
                        and (o.get("target") or {}).get("kind") == target["kind"]
                    )
                    if not mine:
                        continue
                    if o.get("reason") == "compiler-artifact":
                        units += 1
                    elif o.get("reason") == "compiler-message" and (o["message"].get("code") or {}).get("code") == "dead_code":
                        spans = []
                        for s in o["message"]["spans"]:
                            if s["is_primary"] and s.get("text"):
                                t = s["text"][0]
                                spans.append(
                                    {
                                        "file": s["file_name"],
                                        "line": s["line_start"],
                                        "name": t["text"][t["highlight_start"] - 1 : t["highlight_end"] - 1],
                                    }
                                )
                        fh.write(json.dumps({"target": label, "message": o["message"]["message"], "spans": spans}) + "\n")
                        stats["messages"] += 1
                stats["targets"] += 1
                if units > 1:  # the normal build of this target came along (a dev-dependency cycle): ambiguous
                    stats["targets_with_two_units"] += 1
    os.replace(tmp, out)
    return {**stats, "failed": failed}


def _load_truth(path: Path) -> list[dict]:
    items = []
    for line in path.read_text().splitlines():
        msg = json.loads(line)
        for s in msg["spans"]:
            items.append({**s, "message": msg["message"], "target": msg["target"]})
    return items


def score(messages: Path, graph_dir: str, plants: Path | None = None, rows: Path | None = None) -> dict:
    from code_intel.constants import NodeKind
    from code_intel.graph_diff import load_graph

    graph = load_graph(graph_dir)
    graded, other = defaultdict(list), defaultdict(list)
    for n in graph.iter_nodes():
        m = n.metadata or {}
        if m.get("language") != "rust" or n.kind == NodeKind.FILE:
            continue
        bucket = graded if n.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and "dead_status" in m else other
        bucket[(n.file_path, n.name)].append(n)

    def find(index, item):
        cands = [
            n
            for n in index.get((item["file"], item["name"]), ())
            if (n.start_line or 0) <= item["line"] <= (n.end_line or n.start_line or 0)
        ]
        return min(cands, key=lambda n: (n.end_line or 0) - (n.start_line or 0)) if cands else None

    truth: set[str] = set()
    unmatched: Counter = Counter()
    for item in _load_truth(messages):
        node = find(graded, item)
        if node is not None:
            truth.add(node.id)
            continue
        node = find(other, item)
        kind = item["message"].split("`")[0].strip() or "?"
        unmatched[f"{kind} ({node.kind if node is not None else 'no node'})"] += 1

    flagged = {n.id: n for ns in graded.values() for n in ns if n.metadata["dead_status"] == "dead"}
    suspected = {n.id for ns in graded.values() for n in ns if n.metadata["dead_status"] == "suspected"}
    verdicts: dict[str, str] = {}
    for nid, n in flagged.items():
        gated = any(not _TEST_GATE.fullmatch(c) for c in n.metadata.get("cfg", []))
        verdicts[nid] = "dead" if nid in truth else ("unsure" if gated else "alive")
    c = Counter(verdicts.values())
    judged = c["dead"] + c["alive"]
    all_graded = {n.id: n for ns in graded.values() for n in ns}
    out = {
        "graded_functions": len(all_graded),
        "rustc_dead": len(truth),
        "flagged_dead": len(flagged),
        "verdicts": dict(c),
        "precision": round(c["dead"] / judged, 4) if judged else None,
        "recall": round(len(truth & flagged.keys()) / len(truth), 4) if truth else None,
        "suspected": len(suspected),
        "rustc_dead_in_suspected": len(truth & suspected),
        "rustc_items_not_graded": dict(unmatched),
        "false_positives": sorted(
            f"{n.file_path}:{n.start_line} {n.qualified_name or n.name}" for nid, n in flagged.items() if verdicts[nid] == "alive"
        ),
        "missed": sorted(
            f"{all_graded[nid].file_path}:{all_graded[nid].start_line} {all_graded[nid].name} "
            f"[{all_graded[nid].metadata.get('dead_status')}: "
            f"{all_graded[nid].metadata.get('alive_reason') or all_graded[nid].metadata.get('dead_reason') or ''}]"
            for nid in truth - flagged.keys()
        ),
    }
    planted = json.loads(plants.read_text()) if plants is not None else []
    shape_of: dict[str, str] = {}
    if plants is not None:
        confirmed = found = 0
        shapes: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for p in planted:
            node = find(graded, p)
            if node is None or node.id not in truth:
                continue  # rustc does not confirm it (a reachable `pub`, or an uncompiled cfg): not a plant
            shape_of[node.id] = p["shape"]
            confirmed += 1
            shapes[p["shape"]][1] += 1
            if node.id in flagged:
                found += 1
                shapes[p["shape"]][0] += 1
        out["plants"] = {
            "planted": len(planted),
            "confirmed_by_rustc": confirmed,
            "found": found,
            "recall": round(found / confirmed, 4) if confirmed else None,
            "by_shape": {k: f"{v[0]}/{v[1]}" for k, v in sorted(shapes.items())},
        }
    if rows is not None:  # one row per function either side calls dead, for tables across oracles
        tmp = rows.with_name(rows.name + ".tmp")
        with tmp.open("w") as fh:
            for nid in sorted(truth | flagged.keys() | suspected):
                n = all_graded[nid]
                fh.write(
                    json.dumps(
                        {
                            "file": n.file_path,
                            "line": n.start_line,
                            "name": n.name,
                            "qualified_name": n.qualified_name,
                            "dead_status": n.metadata.get("dead_status"),
                            "dead_detail": n.metadata.get("dead_detail"),
                            "rustc_dead": nid in truth,
                            "verdict": verdicts.get(nid),
                            "planted": shape_of.get(nid),
                        }
                    )
                    + "\n"
                )
        os.replace(tmp, rows)
    return out


# -- planted dead code ----------------------------------------------------------------------------------------------

_STRUCT = re.compile(r"^(?:pub(?:\([^)]*\))?\s+)?struct\s+(\w+)\s*[{;(]", re.MULTILINE)
_SHAPES = ("private_fn", "orphan_chain", "dead_cycle", "crate_visible", "allowed", "method", "value_use", "pub_fn")


def _plant_text(shape: str, n: int, struct: str | None) -> tuple[str, list[str]]:
    a, b = f"ci_planted_{n}a", f"ci_planted_{n}b"
    if shape == "orphan_chain":
        return f"fn {a}() -> usize {{\n    {b}() + 1\n}}\n\nfn {b}() -> usize {{\n    0\n}}\n", [a, b]
    if shape == "dead_cycle":
        return (
            f"fn {a}(n: usize) -> usize {{\n    if n == 0 {{ 0 }} else {{ {b}(n - 1) }}\n}}\n\n"
            f"fn {b}(n: usize) -> usize {{\n    {a}(n)\n}}\n"
        ), [a, b]
    if shape == "crate_visible":
        return f"pub(crate) fn {a}() -> usize {{\n    0\n}}\n", [a]
    if shape == "allowed":
        return f"#[allow(dead_code)]\nfn {a}() -> usize {{\n    0\n}}\n", [a]
    if shape == "method" and struct is not None:
        return f"impl {struct} {{\n    fn {a}(&self) -> usize {{\n        0\n    }}\n}}\n", [a]
    if shape == "value_use":  # used only as a value, by a dead function: dead too
        return f"fn {a}() -> Option<usize> {{\n    Some(1).map({b})\n}}\n\nfn {b}(x: usize) -> usize {{\n    x\n}}\n", [a, b]
    if shape == "pub_fn":  # dead unless the module is reachable from a library's root: rustc decides
        return f"pub fn {a}() -> usize {{\n    0\n}}\n", [a]
    return f"fn {a}() -> usize {{\n    0\n}}\n", [a]


def plant(repo: Path, dest: Path, count: int = 56) -> list[dict]:
    """Copy ``repo`` to ``dest`` and append dead functions of eight shapes, round-robin over its non-test source
    files. Writes ``dest/plants.json``; rustc confirms each plant before it counts."""
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(repo, dest, ignore=shutil.ignore_patterns("target", ".git"))
    files = sorted(
        p
        for p in dest.rglob("*.rs")
        if not set(p.relative_to(dest).parts[:-1]) & {"tests", "benches", "examples", "target"}
        and p.name not in ("build.rs", "tests.rs")
        and not p.name.startswith("test")
    )
    if not files:
        raise SystemExit("no source files to plant in")
    plants: list[dict] = []
    added: dict[Path, str] = defaultdict(str)
    i = 0
    while len(plants) < count and i < count * 4:
        f = files[i % len(files)]
        shape = _SHAPES[i % len(_SHAPES)]
        text = f.read_text(errors="replace") + added[f]
        struct = next((m.group(1) for m in _STRUCT.finditer(text) if "<" not in text[m.start() : m.end() + 1]), None)
        if shape == "method" and struct is None:
            shape = "private_fn"
        body, names = _plant_text(shape, i, struct)
        start = text.count("\n") + 2  # after the blank line below
        added[f] += "\n" + body
        for name in names:
            off = body.index(f"fn {name}")
            plants.append({"file": str(f.relative_to(dest)), "line": start + body.count("\n", 0, off), "name": name, "shape": shape})
        i += 1
    for f, extra in added.items():
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(f.read_text(errors="replace") + extra)
        os.replace(tmp, f)
    (dest / "plants.json").write_text(json.dumps(plants, indent=1))
    _commit(dest)  # code-intel builds a git checkout
    return plants


def _commit(repo: Path) -> None:
    """One commit of the copy. Its git directory sits beside it (``<copy>.gitdir``): some sandboxes refuse writes
    to a ``.git/`` directory, and a separate one keeps the copy's tree to the sources alone."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull}
    git = ["git", "-c", "user.name=plant", "-c", "user.email=plant@example.com", "-c", "commit.gpgsign=false"]
    gitdir = repo.resolve().with_name(repo.name + ".gitdir")  # git reads a relative path from the copy
    if gitdir.exists():
        shutil.rmtree(gitdir)
    subprocess.run(["git", "init", "-q", "--template=", f"--separate-git-dir={gitdir}"], cwd=repo, env=env, check=True)
    subprocess.run([*git, "add", "-A"], cwd=repo, env=env, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "planted dead code"], cwd=repo, env=env, check=True)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m eval.rustc_dead_code", description=(__doc__ or "").split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--repo", required=True, type=Path)
    c.add_argument("--out", required=True, type=Path)
    c.add_argument("--jobs", type=int, default=2)
    s = sub.add_parser("score")
    s.add_argument("--messages", required=True, type=Path)
    s.add_argument("--graph", required=True)
    s.add_argument("--plants", type=Path)
    s.add_argument("--json", action="store_true")
    s.add_argument("--rows", type=Path, help="also write one JSON line per function either side calls dead")
    p = sub.add_parser("plant")
    p.add_argument("--repo", required=True, type=Path)
    p.add_argument("--dest", required=True, type=Path)
    p.add_argument("--count", type=int, default=56)
    args = ap.parse_args(argv)
    if args.cmd == "collect":
        print(json.dumps(collect(args.repo, args.out, jobs=args.jobs), indent=1))
    elif args.cmd == "plant":
        plants = plant(args.repo, args.dest, args.count)
        print(f"{len(plants)} planted functions in {args.dest} ({dict(Counter(p['shape'] for p in plants))})")
    else:
        res = score(args.messages, args.graph, args.plants, args.rows)
        if args.json:
            print(json.dumps(res, indent=1))
        else:
            for k, v in res.items():
                if isinstance(v, list):
                    print(f"{k} ({len(v)}):")
                    for line in v[:40]:
                        print(f"  {line}")
                else:
                    print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
