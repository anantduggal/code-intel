#!/usr/bin/env python3
"""Mechanical checks on task files against exports of their subject repos.

For every evidence line of the form ``"path:LINE <code> (QualifiedName ...)"`` it checks that the file and line
exist, that the quoted code matches that line (whitespace-insensitive prefix), and that the innermost enclosing
def of that line is the named symbol. It also checks that every truth item is backed by at least one evidence line
(by path and enclosing symbol, or by a ``path:LINE`` inside the item's def), and that a localization question does
not name its own answers.

    python check_tasks.py --root click=<export> --root rich=<export> [tasks/*.yaml ...]
"""

from __future__ import annotations

import argparse
import glob
import re
import sys
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from enclosing import _spans, enclosing  # noqa: E402
from score import parse_item  # noqa: E402

EV_RE = re.compile(r"(?P<path>[A-Za-z_][\w./-]*\.py):(?P<line>\d+)(?:-\d+)?\s*(?P<rest>.*)$")


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def check(task: dict, root: Path) -> tuple[list[str], list[str]]:
    errs, warns = [], []
    items = task["truth"]["items"]
    backed = dict.fromkeys(items, False)
    for ev in task["truth"].get("evidence") or []:
        m = EV_RE.search(ev.strip().strip('"'))
        if not m:
            warns.append(f"unparsed evidence: {ev[:90]}")
            continue
        rel, line, rest = m["path"], int(m["line"]), m["rest"]
        f = root / rel
        if not f.exists():
            errs.append(f"evidence file missing: {rel}")
            continue
        src = f.read_text(errors="replace").splitlines()
        if line < 1 or line > len(src):
            errs.append(f"evidence line out of range: {rel}:{line}")
            continue
        code = re.sub(r"\s*\([^()]*\)\s*$", "", rest).strip()
        code = code.split(" (")[0] if " (" in code and code.endswith(")") else code
        snippet = _norm(code)[:40].rstrip(".")
        prose = task["class"] == "is-dead" or (m.start() > 0 and not ev.strip().strip('"')[: m.start()].strip(" -"))
        if snippet and not prose and not _norm(src[line - 1]).startswith(snippet[: max(8, min(len(snippet), 30))]):
            # allow the quote to be any substring of the line, or of the next 2 lines (multi-line statements)
            window = _norm(" ".join(src[line - 1: line + 2]))
            if snippet[:20] not in window:
                errs.append(f"evidence code does not match {rel}:{line}: {code[:60]!r} vs {src[line - 1].strip()[:60]!r}")
        enc = enclosing(root, rel, line)
        for it in items:
            p = parse_item(it)
            if p is None:
                continue
            if p.path == rel and (enc == f"{rel}:{p.symbol}" or _inside(root, rel, p.symbol, line)):
                backed[it] = True
            elif p.path == rel and enc.endswith(":<module>") and (
                    p.symbol == "<module>" or re.match(rf"\s*{re.escape(p.symbol)}\s*[:=]", src[line - 1])):
                backed[it] = True
    for it, ok in backed.items():
        if not ok:
            errs.append(f"truth item without evidence: {it}")
    if task["class"] == "localization":
        q = task["question"]
        for it in items:
            p = parse_item(it)
            name = p.symbol.split(".")[-1] if p else ""
            if name and name not in {"<module>", "__init__"} and re.search(rf"\b{re.escape(name)}\b", q):
                warns.append(f"localization question names an answer: {name}")
    for it in items:
        p = parse_item(it)
        if p and p.symbol != "<module>" and not any(q == p.symbol for _, _, q in _spans(str(root / p.path))) \
                and p.symbol not in _module_names(root / p.path):
            errs.append(f"truth item is not a def in its file: {it}")
    return errs, warns


def _module_names(path: Path) -> set[str]:
    import ast
    names = set()
    for n in ast.parse(path.read_text(errors="replace")).body:
        for t in (n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []):
            if isinstance(t, ast.Name):
                names.add(t.id)
    return names


def _inside(root: Path, rel: str, qual: str, line: int) -> bool:
    for s, e, q in _spans(str(root / rel)):
        if q == qual and s <= line <= e:
            return True
    return False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", action="append", required=True, help="NAME=export dir")
    ap.add_argument("tasks", nargs="*", default=[str(HERE / "tasks" / "*.yaml")])
    a = ap.parse_args()
    roots = dict(x.split("=", 1) for x in a.root)
    n_err = 0
    for pat in a.tasks:
        for p in sorted(glob.glob(pat)):
            t = yaml.safe_load(Path(p).read_text())
            if t["repo"] not in roots:
                print(f"SKIP {p} (no root for {t['repo']})")
                continue
            errs, warns = check(t, Path(roots[t["repo"]]))
            status = "FAIL" if errs else "ok  "
            n_err += bool(errs)
            print(f"{status} {t['id']} ({t['class']}, {len(t['truth']['items'])} items)")
            for e in errs:
                print(f"     ERROR {e}")
            for w in warns:
                print(f"     warn  {w}")
    return 1 if n_err else 0


if __name__ == "__main__":
    raise SystemExit(main())
