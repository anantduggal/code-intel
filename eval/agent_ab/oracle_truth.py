#!/usr/bin/env python3
"""Compiler-oracle truth for agent A/B tasks (never code-intel's own output).

For a target symbol it mutates a scratch copy of the subject repo, runs pyright, and keeps the diagnostics that the
mutation caused (absent from a baseline run). Each one is mapped to its enclosing def with ``enclosing.py``.

* ``calls``: add a required keyword-only parameter ``__oracle_req`` to the target's signature. Every call site
  that must change gets a ``reportCallIssue`` that names the sentinel. That is the truth for who-calls.
* ``refs``: rename the target's definition. Every use that would break (calls, imports, annotations, base classes,
  attribute reads, callbacks) gets a diagnostic that names the old name. That is the truth for impact on deletion.

The oracle cannot see uses through untyped (Unknown) receivers, so it also lists every textual occurrence of the
name that it did not flag (``residual``). A task is only written once every residual is hand-checked.

    python oracle_truth.py --root <export dir> --pyright <bin> calls src/click/core.py Context.invoke
"""

from __future__ import annotations

import argparse
import ast
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from enclosing import enclosing

SENTINEL = "__oracle_req"
CONFIG = {"include": ["."], "exclude": ["**/node_modules", "**/__pycache__", "**/.*"], "typeCheckingMode": "basic",
          "enableTypeIgnoreComments": False, "reportCallIssue": "error", "pythonVersion": "3.12"}


def _run_pyright(pyright: str, root: Path) -> list[dict]:
    r = subprocess.run([pyright, "--outputjson", "-p", str(root / "pyrightconfig.json")], cwd=root,
                       capture_output=True, text=True)
    try:
        return json.loads(r.stdout).get("generalDiagnostics", [])
    except json.JSONDecodeError as err:
        raise SystemExit(f"pyright failed: {r.stderr[:500]}") from err


def _key(d: dict, root: Path) -> tuple:
    return (Path(d["file"]).resolve().relative_to(root.resolve()).as_posix(), d["range"]["start"]["line"] + 1,
            d.get("rule"), d["message"])


def _find_def(tree: ast.AST, qual: str) -> ast.AST | None:
    parts = qual.split(".")
    nodes = [tree]
    for p in parts:
        nxt = None
        for n in nodes:
            for ch in ast.iter_child_nodes(n):
                if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and ch.name == p:
                    nxt = ch
        if nxt is None:
            return None
        nodes = [nxt]
    return nodes[0]


def mutate(src: str, qual: str, mode: str, sentinel: str = SENTINEL) -> tuple[str, int]:
    tree = ast.parse(src)
    node = _find_def(tree, qual)
    if node is None:
        raise SystemExit(f"definition {qual} not found")
    lines = src.splitlines(keepends=True)
    name = node.name
    if mode == "refs":
        ln = node.lineno - 1
        lines[ln] = re.sub(rf"\b(def|class)\s+{re.escape(name)}\b", rf"\1 {name}__oracle_gone", lines[ln], count=1)
        return "".join(lines), node.lineno
    if isinstance(node, ast.ClassDef):
        raise SystemExit("calls mode needs a function or method")
    a = node.args
    has_star = a.vararg is not None or a.kwonlyargs
    # insert before **kwargs if present, else before the closing paren of the signature
    body_start = node.body[0].lineno
    seg_lines = lines[node.lineno - 1: body_start - 1] if body_start > node.lineno else [lines[node.lineno - 1]]
    seg = "".join(seg_lines)
    text = f"{'' if has_star else '*, '}{sentinel}"
    if a.kwarg is not None:
        m = re.search(rf"\*\*\s*{re.escape(a.kwarg.arg)}\b", seg)
        new = seg[: m.start()] + text + ", " + seg[m.start():]
    else:
        close = _signature_close(seg)
        before = seg[:close]
        stripped = before.rstrip()
        trailing = before[len(stripped):]  # keep the newline + indent before a ')' on its own line
        sep = "" if stripped.endswith("(") else (" " if stripped.endswith(",") else ", ")
        new = stripped + sep + text + trailing + seg[close:]
    out = [*lines[: node.lineno - 1], new, *lines[node.lineno - 1 + len(seg_lines):]]
    joined = "".join(out)
    if joined.count("\n") != src.count("\n"):
        raise SystemExit("mutation changed the line count")
    return joined, node.lineno


def _signature_close(seg: str) -> int:
    """Index of the ')' that closes the parameter list (first '(' after 'def name')."""
    i = seg.index("(", seg.index("def "))
    depth = 0
    for j in range(i, len(seg)):
        c = seg[j]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return j
    raise SystemExit("unbalanced signature")


def _prepare(src_root: Path, work: Path, pyright: str, include: list[str]) -> set:
    if not (work / ".baseline.json").exists():
        if work.exists():
            shutil.rmtree(work)
        shutil.copytree(src_root, work)
        (work / "pyrightconfig.json").write_text(json.dumps({**CONFIG, "include": include}))
        (work / ".baseline.json").write_text(json.dumps(_run_pyright(pyright, work)))
    return {_key(d, work) for d in json.loads((work / ".baseline.json").read_text())}


def _is_property(src_root: Path, rel: str, qual: str) -> bool:
    node = _find_def(ast.parse((src_root / rel).read_text()), qual)
    return node is not None and any(
        (isinstance(d, ast.Name) and d.id in {"property", "cached_property"}) or
        (isinstance(d, ast.Attribute) and d.attr in {"setter", "getter", "deleter", "cached_property"})
        for d in getattr(node, "decorator_list", []))


def calls_multi(src_root: Path, work: Path, pyright: str, base: set, targets: list[str]) -> dict[str, list]:
    """One pyright run for many targets (``path:Qual``), each with its own sentinel. -> {target: [(rel, line)]}"""
    by_file: dict[str, list[tuple[int, str]]] = {}
    sentinels = {}
    for i, t in enumerate(targets):
        rel, qual = t.split(":", 1)
        by_file.setdefault(rel, []).append((i, qual))
        sentinels[f"{SENTINEL}_{i}"] = t
    originals = {}
    def_lines = {}
    try:
        for rel, items in by_file.items():
            f = work / rel
            originals[rel] = f.read_text()
            text = originals[rel]
            for i, qual in items:
                text, dl = mutate(text, qual, "calls", f"{SENTINEL}_{i}")
                def_lines[targets[i]] = dl
            f.write_text(text)
        diags = _run_pyright(pyright, work)
    finally:
        for rel, text in originals.items():
            (work / rel).write_text(text)
    out: dict[str, list] = {t: [] for t in targets}
    for d in diags:
        if _key(d, work) in base:
            continue
        if d.get("rule") != "reportCallIssue":  # protocol mismatches also name the sentinel; they are not calls
            continue
        for m in re.finditer(rf"{SENTINEL}_(\d+)", d["message"]):
            t = sentinels.get(m.group(0))
            if t:
                k = _key(d, work)
                out[t].append((k[0], k[1]))
    return {t: sorted(set(v)) for t, v in out.items()}


def _call_index(src_root: Path) -> tuple[dict[str, list[tuple[str, int, str]]], dict[str, int]]:
    """name -> call sites (rel, line, how) with how in bare / self / super / attr; name -> number of defs."""
    calls: dict[str, list[tuple[str, int, str]]] = {}
    defs: dict[str, int] = {}
    for p in sorted(src_root.rglob("*.py")):
        rel = p.relative_to(src_root).as_posix()
        try:
            tree = ast.parse(p.read_text(errors="replace"))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            if isinstance(n, ast.Call):
                f = n.func
                nm = f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else None
                if nm:
                    if isinstance(f, ast.Name):
                        how = "bare"
                    elif isinstance(f.value, ast.Name) and f.value.id in ("self", "cls"):
                        how = "self"
                    elif isinstance(f.value, ast.Call) and getattr(f.value.func, "id", "") == "super":
                        how = "super"
                    else:
                        how = "attr"
                    calls.setdefault(nm, []).append((rel, f.lineno if hasattr(f, "lineno") else n.lineno, how))
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                defs[n.name] = defs.get(n.name, 0) + 1
    return calls, defs


def impact_bfs(src_root: Path, work: Path, pyright: str, base: set, target: str, depth: int,
               scope: list[str]) -> dict:
    """Transitive static callers of ``target`` up to ``depth`` levels, restricted to paths under ``scope``.

    Each level = pyright sites, plus by-name call sites pyright did not flag ("residual"): auto-included when the
    name has exactly one definition in the repo, otherwise listed under ``review`` for a hand decision.
    """
    def in_scope(rel: str) -> bool:  # library code only: test directories never count as scope
        if "/tests/" in "/" + rel:
            return False
        return any(rel.startswith(p) for p in scope) if scope else True
    cidx, didx = _call_index(src_root)
    review: list[str] = []
    auto: list[str] = []
    levels: dict[str, int] = {}
    evidence: list[str] = []
    skipped: list[str] = []
    frontier = [target]
    seen = {target}
    for lvl in range(1, depth + 1):
        if not frontier:
            break
        res = calls_multi(src_root, work, pyright, base, frontier)
        nxt = []
        for callee, sites in list(res.items()):
            cq = callee.split(":", 1)[1]
            name = cq.split(".")[-1]
            if name == "__init__":  # constructor calls are ClassName(...): pyright sees them, by-name cannot
                continue
            flagged = set(sites)
            unique = didx.get(name, 0) == 1
            crel = callee.split(":", 1)[0]
            cls = cq.rsplit(".", 1)[0] if "." in cq else None
            for rel, line, how in cidx.get(name, []):
                if (rel, line) in flagged or not in_scope(rel):
                    continue
                it = enclosing(src_root, rel, line)
                code = (src_root / rel).read_text().splitlines()[line - 1].strip()
                entry = f"{rel}:{line} {code[:100]} ({it.split(':', 1)[1]} -> {cq}) [{how}]"
                # auto only when the call can only mean this def: a bare call of a repo-unique function name, or
                # self./cls. inside the target's own class with a repo-unique name. str.rstrip etc. stay in review.
                own_class = cls is not None and rel == crel and it.split(":", 1)[1].startswith(cls + ".")
                if unique and ((how == "bare" and cls is None) or (how == "self" and own_class)):
                    auto.append(entry)
                    res[callee] = sorted(set(res[callee]) | {(rel, line)})
                else:
                    review.append(entry)
        for callee, sites in res.items():
            for rel, line in sites:
                if not in_scope(rel):
                    continue
                it = enclosing(src_root, rel, line)
                code = (src_root / rel).read_text().splitlines()[line - 1].strip()
                evidence.append(f"{rel}:{line} {code[:100]} ({it.split(':', 1)[1]} -> {callee.split(':', 1)[1]})")
                if it not in levels:
                    levels[it] = lvl
                if it not in seen:
                    seen.add(it)
                    sym = it.split(":", 1)[1]
                    if sym == "<module>" or _is_property(src_root, *it.split(":", 1)):
                        skipped.append(it)
                    else:
                        nxt.append(it)
        frontier = nxt
    return {"target": target, "depth": depth, "scope": scope,
            "items": sorted(levels, key=lambda k: (levels[k], k)), "levels": levels, "evidence": evidence,
            "not_expanded": skipped, "auto_included_residual": auto, "review": review}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True, help="an export of the subject repo (it is copied, not changed)")
    ap.add_argument("--pyright", required=True)
    ap.add_argument("--work", default=None, help="reuse a scratch copy + baseline between calls")
    ap.add_argument("mode", choices=["calls", "refs", "impact"])
    ap.add_argument("--depth", type=int, default=2)
    ap.add_argument("--scope", default="", help="comma list of path prefixes kept in impact mode (e.g. rich/)")
    ap.add_argument("--include", default=".", help="comma list of pyright include roots")
    ap.add_argument("path")
    ap.add_argument("qual")
    a = ap.parse_args()
    src_root = Path(a.root)
    work = Path(a.work) if a.work else Path(tempfile.mkdtemp(prefix="oracle-"))
    base = _prepare(src_root, work, a.pyright, [x for x in a.include.split(",") if x])
    if a.mode == "impact":
        res = impact_bfs(src_root, work, a.pyright, base, f"{a.path}:{a.qual}", a.depth,
                         [x for x in a.scope.split(",") if x])
        print(json.dumps(res, indent=1))
        return 0
    target = work / a.path
    orig = target.read_text()
    mutated, def_line = mutate(orig, a.qual, a.mode)
    name = a.qual.split(".")[-1]
    try:
        target.write_text(mutated)
        diags = _run_pyright(a.pyright, work)
    finally:
        target.write_text(orig)
    new = [d for d in diags if _key(d, work) not in base]
    if a.mode == "calls":
        hits = [d for d in new if SENTINEL in d["message"] and d.get("rule") == "reportCallIssue"]
    else:
        hits = [d for d in new if re.search(rf'"{re.escape(name)}"', d["message"])]
    sites = sorted({(_key(d, work)[0], _key(d, work)[1]) for d in hits})
    items, evidence = [], []
    for rel, line in sites:
        if rel == a.path and line == def_line:
            continue
        it = enclosing(src_root, rel, line)
        code = (src_root / rel).read_text().splitlines()[line - 1].strip()
        evidence.append(f"{rel}:{line} {code[:110]} ({it.split(':', 1)[1]})")
        if it not in items:
            items.append(it)
    # residual: textual occurrences of the name the oracle did not flag
    flagged = set(sites) | {(a.path, def_line)}
    residual = []
    pat = re.compile(rf"\b{re.escape(name)}\b")
    for p in sorted(src_root.rglob("*.py")):
        rel = p.relative_to(src_root).as_posix()
        for i, ln in enumerate(p.read_text(errors="replace").splitlines(), 1):
            if pat.search(ln) and (rel, i) not in flagged:
                residual.append(f"{rel}:{i} {ln.strip()[:120]}")
    # code references by name (ast Name / Attribute / import alias) among the residual lines, with their enclosing
    # symbol, and other definitions with the same name (if any, name-based references are ambiguous)
    code_refs, same_name_defs = [], []
    for p in sorted(src_root.rglob("*.py")):
        rel = p.relative_to(src_root).as_posix()
        try:
            tree = ast.parse(p.read_text(errors="replace"))
        except SyntaxError:
            continue
        for n in ast.walk(tree):
            line = None
            if (isinstance(n, ast.Name) and n.id == name) or (isinstance(n, ast.Attribute) and n.attr == name):
                line = n.lineno
            elif isinstance(n, ast.alias) and n.name.split(".")[-1] == name:
                line = n.lineno
            elif isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and n.name == name:
                if not (rel == a.path and n.lineno == def_line):
                    same_name_defs.append(f"{rel}:{n.lineno}")
            if line is not None and (rel, line) not in flagged:
                it = enclosing(src_root, rel, line)
                code_refs.append(f"{rel}:{line} -> {it.split(':', 1)[1]}")
    code_refs = sorted(set(code_refs))
    print(json.dumps({"mode": a.mode, "target": f"{a.path}:{a.qual}", "items": items, "evidence": evidence,
                      "n_sites": len(sites), "residual": residual, "code_refs_unflagged": code_refs,
                      "same_name_defs": same_name_defs, "other_new_diags": len(new) - len(hits)}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
