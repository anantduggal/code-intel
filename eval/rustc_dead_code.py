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
from dataclasses import dataclass
from pathlib import Path

from code_intel.constants import NodeKind
from code_intel.graph_diff import load_graph
from code_intel.tests.hermetic_git import GIT_SETTINGS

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
    stats: Counter = Counter()
    failed: list[str] = []
    tmp = out.with_name(out.name + ".tmp")
    with tmp.open("w") as fh:
        for pkg, target, selection in _targets(cargo, repo, env):
            label = f"{pkg['name']} {target['kind'][0]} {target['name']}"
            cmd = [cargo, "check", "--offline", "-p", pkg["name"], *selection, "-j", str(jobs), "--message-format=json"]
            proc = subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True, check=False)
            if proc.returncode != 0:  # a target that fails to build is reported, not fatal
                failed.append(f"{label}: {proc.stderr.strip().splitlines()[-1:]}")
                continue
            messages, units = _dead_code_messages(proc.stdout, pkg, target, label)
            for message in messages:
                fh.write(json.dumps(message) + "\n")
                stats["messages"] += 1
            stats["targets"] += 1
            if units > 1:  # the normal build of this target came along (a dev-dependency cycle): ambiguous
                stats["targets_with_two_units"] += 1
    os.replace(tmp, out)
    return {**stats, "failed": failed}


def _targets(cargo: str, repo: Path, env: dict):
    """(package, target, cargo selection) of each workspace target cargo can check on its own."""
    cmd = [cargo, "metadata", "--offline", "--no-deps", "--format-version", "1"]
    meta = json.loads(subprocess.run(cmd, cwd=repo, env=env, capture_output=True, text=True, check=True).stdout)
    for pkg in meta["packages"]:
        for target in pkg["targets"]:
            selection = _select(target["kind"][0], target["name"])
            if selection is not None:
                yield pkg, target, selection


def _dead_code_messages(stdout: str, pkg: dict, target: dict, label: str) -> tuple[list[dict], int]:
    """The target's own dead_code warnings, and how many of its compilation units cargo built."""
    messages: list[dict] = []
    units = 0
    for line in stdout.splitlines():
        o = json.loads(line) if line.startswith("{") else None
        if o is None or not _of_target(o, pkg, target):
            continue
        if o.get("reason") == "compiler-artifact":
            units += 1
        elif o.get("reason") == "compiler-message" and (o["message"].get("code") or {}).get("code") == "dead_code":
            messages.append({"target": label, "message": o["message"]["message"], "spans": _primary_spans(o["message"])})
    return messages, units


def _of_target(o: dict, pkg: dict, target: dict) -> bool:
    own = o.get("target") or {}
    return o.get("package_id") == pkg["id"] and own.get("name") == target["name"] and own.get("kind") == target["kind"]


def _primary_spans(message: dict) -> list[dict]:
    """file, line and the highlighted name of each primary span that carries its text."""
    return [
        {"file": s["file_name"], "line": s["line_start"], "name": _highlight(s["text"][0])}
        for s in message["spans"]
        if s["is_primary"] and s.get("text")
    ]


def _highlight(t: dict) -> str:
    return t["text"][t["highlight_start"] - 1 : t["highlight_end"] - 1]


def _load_truth(path: Path) -> list[dict]:
    items = []
    for line in path.read_text().splitlines():
        msg = json.loads(line)
        for s in msg["spans"]:
            items.append({**s, "message": msg["message"], "target": msg["target"]})
    return items


def _find(index: dict, item: dict):
    """The narrowest node named ``item["name"]`` in its file whose lines hold its line, or None."""
    cands = [
        n for n in index.get((item["file"], item["name"]), ()) if (n.start_line or 0) <= item["line"] <= (n.end_line or n.start_line or 0)
    ]
    return min(cands, key=lambda n: (n.end_line or 0) - (n.start_line or 0)) if cands else None


def _rust_nodes(graph) -> tuple[dict, dict]:
    """(file, name) -> the Rust functions and methods dead code judged, and every other Rust symbol."""
    graded, other = defaultdict(list), defaultdict(list)
    for n in graph.iter_nodes():
        m = n.metadata or {}
        if m.get("language") == "rust" and n.kind != NodeKind.FILE:
            judged = n.kind in (NodeKind.FUNCTION, NodeKind.METHOD) and "dead_status" in m
            (graded if judged else other)[(n.file_path, n.name)].append(n)
    return graded, other


@dataclass
class _Grading:
    """code-intel's verdicts on one graph next to rustc's dead items."""

    graded: dict  # (file, name) -> the functions and methods dead code judged
    truth: set[str]  # node ids rustc calls dead
    unmatched: Counter  # rustc's dead items with no judged node, by item kind and node kind

    def __post_init__(self) -> None:
        self.all_graded = {n.id: n for ns in self.graded.values() for n in ns}
        self.flagged = {nid: n for nid, n in self.all_graded.items() if n.metadata["dead_status"] == "dead"}
        self.suspected = {nid for nid, n in self.all_graded.items() if n.metadata["dead_status"] == "suspected"}
        self.verdicts = {nid: self._verdict(nid, n) for nid, n in self.flagged.items()}

    def _verdict(self, nid: str, n) -> str:
        """dead when rustc agrees; unsure when a cfg other than cfg(test) kept it out of this build; else alive."""
        if nid in self.truth:
            return "dead"
        return "unsure" if any(not _TEST_GATE.fullmatch(c) for c in n.metadata.get("cfg", [])) else "alive"

    def summary(self) -> dict:
        """Counts, precision and recall, and the false positives and misses by place and name."""
        c = Counter(self.verdicts.values())
        judged = c["dead"] + c["alive"]
        return {
            "graded_functions": len(self.all_graded),
            "rustc_dead": len(self.truth),
            "flagged_dead": len(self.flagged),
            "verdicts": dict(c),
            "precision": round(c["dead"] / judged, 4) if judged else None,
            "recall": round(len(self.truth & self.flagged.keys()) / len(self.truth), 4) if self.truth else None,
            "suspected": len(self.suspected),
            "rustc_dead_in_suspected": len(self.truth & self.suspected),
            "rustc_items_not_graded": dict(self.unmatched),
            "false_positives": sorted(
                f"{n.file_path}:{n.start_line} {n.qualified_name or n.name}"
                for nid, n in self.flagged.items()
                if self.verdicts[nid] == "alive"
            ),
            "missed": sorted(self._missed(self.all_graded[nid]) for nid in self.truth - self.flagged.keys()),
        }

    @staticmethod
    def _missed(n) -> str:
        why = n.metadata.get("alive_reason") or n.metadata.get("dead_reason") or ""
        return f"{n.file_path}:{n.start_line} {n.name} [{n.metadata.get('dead_status')}: {why}]"

    def plants(self, planted: list[dict]) -> tuple[dict, dict[str, str]]:
        """Recall on the plants rustc confirms, by shape; and node id -> shape of each confirmed plant."""
        shape_of: dict[str, str] = {}
        shapes: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # shape -> [found, confirmed]
        for p in planted:
            node = _find(self.graded, p)
            if node is None or node.id not in self.truth:
                continue  # rustc does not confirm it (a reachable `pub`, or an uncompiled cfg): not a plant
            shape_of[node.id] = p["shape"]
            shapes[p["shape"]][1] += 1
            shapes[p["shape"]][0] += node.id in self.flagged
        found, confirmed = sum(v[0] for v in shapes.values()), sum(v[1] for v in shapes.values())
        report = {
            "planted": len(planted),
            "confirmed_by_rustc": confirmed,
            "found": found,
            "recall": round(found / confirmed, 4) if confirmed else None,
            "by_shape": {k: f"{v[0]}/{v[1]}" for k, v in sorted(shapes.items())},
        }
        return report, shape_of

    def write_rows(self, rows: Path, shape_of: dict[str, str]) -> None:
        """One JSON line per function either side calls dead, for tables across oracles."""
        tmp = rows.with_name(rows.name + ".tmp")
        with tmp.open("w") as fh:
            for nid in sorted(self.truth | self.flagged.keys() | self.suspected):
                fh.write(json.dumps(self._row(nid, shape_of)) + "\n")
        os.replace(tmp, rows)

    def _row(self, nid: str, shape_of: dict[str, str]) -> dict:
        n = self.all_graded[nid]
        return {
            "file": n.file_path,
            "line": n.start_line,
            "name": n.name,
            "qualified_name": n.qualified_name,
            "dead_status": n.metadata.get("dead_status"),
            "dead_detail": n.metadata.get("dead_detail"),
            "rustc_dead": nid in self.truth,
            "verdict": self.verdicts.get(nid),
            "planted": shape_of.get(nid),
        }


def _match_truth(graded: dict, other: dict, messages: Path) -> tuple[set[str], Counter]:
    """The judged nodes rustc calls dead, and its dead items no judged node matches (by item and node kind)."""
    truth: set[str] = set()
    unmatched: Counter = Counter()
    for item in _load_truth(messages):
        node = _find(graded, item)
        if node is not None:
            truth.add(node.id)
            continue
        node = _find(other, item)
        kind = item["message"].split("`")[0].strip() or "?"
        unmatched[f"{kind} ({node.kind if node is not None else 'no node'})"] += 1
    return truth, unmatched


def score(messages: Path, graph_dir: str, plants: Path | None = None, rows: Path | None = None) -> dict:
    """Grade the graph's dead-code verdicts on Rust functions and methods against rustc's warnings."""
    graded, other = _rust_nodes(load_graph(graph_dir))
    grading = _Grading(graded, *_match_truth(graded, other, messages))
    out = grading.summary()
    shape_of: dict[str, str] = {}
    if plants is not None:
        out["plants"], shape_of = grading.plants(json.loads(plants.read_text()))
    if rows is not None:
        grading.write_rows(rows, shape_of)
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
    files = _plant_files(dest)
    plants: list[dict] = []
    added: dict[Path, str] = defaultdict(str)
    i = 0
    while len(plants) < count and i < count * 4:
        plants += _plant_one(files[i % len(files)], i, added, dest)
        i += 1
    for f, extra in added.items():
        tmp = f.with_name(f.name + ".tmp")
        tmp.write_text(f.read_text(errors="replace") + extra)
        os.replace(tmp, f)
    (dest / "plants.json").write_text(json.dumps(plants, indent=1))
    _commit(dest)  # code-intel builds a git checkout
    return plants


def _plant_files(dest: Path) -> list[Path]:
    """The copy's non-test Rust sources, sorted."""
    files = sorted(
        p
        for p in dest.rglob("*.rs")
        if not set(p.relative_to(dest).parts[:-1]) & {"tests", "benches", "examples", "target"}
        and p.name not in ("build.rs", "tests.rs")
        and not p.name.startswith("test")
    )
    if not files:
        raise SystemExit("no source files to plant in")
    return files


def _plant_one(f: Path, i: int, added: dict[Path, str], dest: Path) -> list[dict]:
    """Append plant ``i`` (shape ``i`` round-robin) to what ``f`` gets; returns its functions."""
    shape = _SHAPES[i % len(_SHAPES)]
    text = f.read_text(errors="replace") + added[f]
    struct = next((m.group(1) for m in _STRUCT.finditer(text) if "<" not in text[m.start() : m.end() + 1]), None)
    if shape == "method" and struct is None:
        shape = "private_fn"
    body, names = _plant_text(shape, i, struct)
    start = text.count("\n") + 2  # after the blank line below
    added[f] += "\n" + body
    rel = str(f.relative_to(dest))
    return [{"file": rel, "line": start + body.count("\n", 0, body.index(f"fn {name}")), "name": name, "shape": shape} for name in names]


def _commit(repo: Path) -> None:
    """One commit of the copy. Its git directory sits beside it (``<copy>.gitdir``): some sandboxes refuse writes
    to a ``.git/`` directory, and a separate one keeps the copy's tree to the sources alone."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": GIT_SETTINGS}
    git = ["git", "-c", "user.name=plant", "-c", "user.email=plant@example.com", "-c", "commit.gpgsign=false"]
    gitdir = repo.resolve().with_name(repo.name + ".gitdir")  # git reads a relative path from the copy
    if gitdir.exists():
        shutil.rmtree(gitdir)
    subprocess.run(["git", "init", "-q", "--template=", f"--separate-git-dir={gitdir}"], cwd=repo, env=env, check=True)
    subprocess.run([*git, "add", "-A"], cwd=repo, env=env, check=True)
    subprocess.run([*git, "commit", "-q", "-m", "planted dead code"], cwd=repo, env=env, check=True)


def main(argv: list[str] | None = None) -> int:
    """collect | score | plant, as the module docstring shows."""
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
