#!/usr/bin/env python3
"""CALLS recall against Jedi, over every call site in non-test code (dev extra only).

For each call expression, Jedi (static; it never runs the subject code) is asked where the callee name goes
(``goto`` following imports; ``infer`` when goto stops at a variable). A site counts when Jedi lands on a
function, method or class defined in the repo. Truth is then the pair (innermost extracted enclosing symbol
→ that definition), matching how the graph attributes calls (a def the parser does not extract hands its
calls to the enclosing symbol or file). Recall is the share of true pairs that the graph has as CALLS edges,
overall and by call shape:

  bare      f()                  self      self.m()             self_attr  self.a.m()
  super     super().m()          chained   f().m() / T().m()    module     mod.f() (mod imported)
  local     x.m() (anything else with a name receiver)          other      a.b.c.m(), subscripts, ...

Usage (from the repo root; the checkout must be at the sha the graph was built from):
    uv run --extra dev python eval/jedi_recall.py --db <graph.db> --src <checkout> [--misses out.tsv] [--include-tests]
"""

from __future__ import annotations

import argparse
import os
import sys
from collections import Counter, defaultdict
from pathlib import Path

import tree_sitter_python
from tree_sitter import Language, Parser

PY = Language(tree_sitter_python.language())


def _shape(fn) -> str:
    if fn.type == "identifier":
        return "bare"
    if fn.type != "attribute":
        return "other"
    obj = fn.child_by_field_name("object")
    if obj is None:
        return "other"
    if obj.type == "identifier":
        return "self" if obj.text == b"self" else "local"
    if obj.type == "call":
        inner = obj.child_by_field_name("function")
        return "super" if inner is not None and inner.text == b"super" else "chained"
    if obj.type == "attribute":
        head = obj.child_by_field_name("object")
        if head is not None and head.type == "identifier" and head.text == b"self":
            return "self_attr"
    return "other"


def _load_graph(db: str):
    import kuzu

    conn = kuzu.Connection(kuzu.Database(db, read_only=True))
    res = conn.execute(
        "MATCH (n:CodeNode) WHERE n.kind IN ['Function', 'Method', 'Class', 'File'] "
        "RETURN n.id, n.kind, n.name, n.file_path, n.start_line, n.end_line"
    )
    by_file: dict[str, list[tuple[int, int, str, str, str]]] = defaultdict(list)
    while res.has_next():
        nid, kind, name, fp, start, end = res.get_next()
        if kind != "File":
            by_file[fp].append((start or 0, end or 0, nid, kind, name))
    for spans in by_file.values():
        spans.sort()
    edges = set()
    res = conn.execute("MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE r.type = 'CALLS' RETURN a.id, b.id")
    while res.has_next():
        edges.add(tuple(res.get_next()))
    return by_file, edges


def _enclosing(spans, file_path: str, line: int) -> str:
    """Innermost extracted symbol whose span holds ``line``; else the file."""
    best = None
    for start, end, nid, kind, _ in spans:
        if start <= line <= end and kind in ("Function", "Method", "Class"):
            if best is None or start >= best[0]:
                best = (start, nid)
    return best[1] if best else f"{file_path}:{Path(file_path).name}:File"


def _definition_id(spans, line: int, name: str) -> str | None:
    """The graph node defined at ``line`` (decorators may put start_line above the ``def``)."""
    for start, end, nid, kind, nname in spans:
        if nname == name and start <= line <= min(end, start + 40) and kind in ("Function", "Method", "Class"):
            return nid
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--src", required=True)
    ap.add_argument("--include-tests", action="store_true")
    ap.add_argument("--misses", help="write the missed (caller, callee, site, shape) rows here")
    args = ap.parse_args()

    import jedi

    jedi.settings.cache_directory = os.path.join(os.environ.get("TMPDIR", "/tmp"), "code-intel-jedi-cache")
    src = Path(args.src).resolve()
    paths = [str(src)] + ([str(src / "src")] if (src / "src").is_dir() else [])
    stdlib = [p for p in sys.path if p and "site-packages" not in p]
    project = jedi.Project(path=str(src), sys_path=paths + stdlib, smart_sys_path=False)

    by_file, edges = _load_graph(args.db)
    parser = Parser(PY)
    truth: dict[tuple[str, str], tuple[str, str]] = {}  # (caller, callee) -> (site, shape)
    sites = Counter()
    for rel in sorted(by_file):
        if not rel.endswith(".py"):
            continue
        parts = rel.split("/")
        is_test = parts[-1].startswith("test_") or parts[-1] == "conftest.py" or any(p in ("tests", "test") for p in parts[:-1])
        if is_test and not args.include_tests:
            continue
        try:
            text = (src / rel).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        tree = parser.parse(text.encode())
        script = jedi.Script(text, path=str(src / rel), project=project)
        stack = [tree.root_node]
        while stack:
            node = stack.pop()
            stack.extend(node.children)
            if node.type != "call":
                continue
            fn = node.child_by_field_name("function")
            if fn is None:
                continue
            name_node = fn if fn.type == "identifier" else fn.child_by_field_name("attribute") if fn.type == "attribute" else None
            if name_node is None:
                continue
            line, col = name_node.start_point[0] + 1, name_node.start_point[1]
            try:
                found = script.goto(line, col, follow_imports=True)
                if not any(d.type in ("function", "class") for d in found):
                    found = list(found) + list(script.infer(line, col))
            except Exception:  # noqa: BLE001 - Jedi raises internal errors on unusual code
                continue
            target = None
            for d in found:
                if d.type not in ("function", "class") or d.module_path is None:
                    continue
                drel = os.path.relpath(str(d.module_path), str(src))
                if drel.startswith(".."):
                    continue
                target = _definition_id(by_file.get(drel, ()), d.line, d.name)
                if target:
                    break
            if target is None:
                continue
            caller = _enclosing(by_file[rel], rel, line)
            if caller == target:
                continue  # recursion: the graph records no self-edge
            shape = _shape(fn)
            sites[shape] += 1
            truth.setdefault((caller, target), (f"{rel}:{line}", shape))

    hit = {k for k in truth if k in edges}
    by_shape = Counter(v[1] for v in truth.values())
    hit_shape = Counter(truth[k][1] for k in hit)
    print(f"CALLS recall vs Jedi: {args.db}")
    print(f"  true (caller, callee) pairs {len(truth)}; in graph {len(hit)}; recall {len(hit) / max(len(truth), 1):.3f}; "
          f"missed {len(truth) - len(hit)}")
    for shape, n in by_shape.most_common():
        print(f"    {shape:10s} {hit_shape[shape]:5d}/{n:<5d} {hit_shape[shape] / n:.3f}")
    if args.misses:
        with open(args.misses, "w", encoding="utf-8") as f:
            f.write("caller\tcallee\tsite\tshape\n")
            for (caller, target), (site, shape) in sorted(truth.items()):
                if (caller, target) not in edges:
                    f.write(f"{caller}\t{target}\t{site}\t{shape}\n")


if __name__ == "__main__":
    main()
