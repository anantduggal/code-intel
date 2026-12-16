#!/usr/bin/env python3
"""Map ``file:line`` evidence to ``file:QualifiedName`` items (the innermost enclosing def or class), with Python's
own ``ast``. Used to turn hand-verified evidence lines into task truth; it never consults code-intel.

    python enclosing.py --root <repo> src/click/core.py:1753 src/click/parser.py:123
"""

from __future__ import annotations

import argparse
import ast
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=None)
def _spans(path: str) -> list[tuple[int, int, str]]:
    tree = ast.parse(Path(path).read_text(encoding="utf-8", errors="replace"))
    out: list[tuple[int, int, str]] = []

    def walk(node: ast.AST, prefix: str) -> None:
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qn = f"{prefix}.{ch.name}" if prefix else ch.name
                start = min([ch.lineno] + [d.lineno for d in ch.decorator_list])
                out.append((start, ch.end_lineno or ch.lineno, qn))
                walk(ch, qn)
            else:
                walk(ch, prefix)

    walk(tree, "")
    return out


def enclosing(root: Path, rel: str, line: int) -> str:
    best = None
    for s, e, qn in _spans(str(root / rel)):
        if s <= line <= e and (best is None or s >= best[0]):
            best = (s, e, qn)
    return f"{rel}:{best[2] if best else '<module>'}"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", required=True)
    ap.add_argument("refs", nargs="+", help="path:line")
    a = ap.parse_args()
    root = Path(a.root)
    seen = []
    for r in a.refs:
        rel, ln = r.rsplit(":", 1)
        item = enclosing(root, rel, int(ln))
        print(f"{r}\t{item}")
        if item not in seen:
            seen.append(item)
    print("--- unique:")
    for s in seen:
        print(s)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
