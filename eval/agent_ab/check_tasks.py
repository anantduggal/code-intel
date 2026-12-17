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
import functools
import glob
import re
import sys
from collections import defaultdict
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from enclosing import _spans, enclosing  # noqa: E402
from score import Item, parse_item  # noqa: E402

EV_RE = re.compile(r"(?P<path>[A-Za-z_][\w./-]*\.(?:py|go|rs|ts|tsx|js|jsx|java)):(?P<line>\d+)(?:-\d+)?\s*(?P<rest>.*)$")
# Outside Python there is no ast to find the enclosing def: the generated evidence names it, `(Caller -> Callee)`, and
# the checker verifies the quoted code, that the callee's name is on the line, and that the caller is a def in its file.
USE_RE = re.compile(r"\buse\s[^;]*;", re.S)  # a Rust `use` declaration, braces and line breaks included
# a TypeScript / JavaScript named import or re-export list: `import { printForError as print } from ...`
NAMED_RE = re.compile(r"\b(?:import|export)\s+(?:type\s+)?\{[^}]*\}")
# the declarations whose `x as y` pairs rename a function, by file suffix (never `x as u32` casts or `as Type`)
ALIAS_DECL = {".rs": USE_RE, **dict.fromkeys((".ts", ".tsx", ".js", ".jsx"), NAMED_RE)}
ALIAS_RE = re.compile(r"\b(\w+)\s+as\s+(\w+)\b")
ARROW_RE = re.compile(r"\((?P<caller>[^()]+?) -> (?P<callee>[^()]+)\)\s*$")
DEF_KW = {
    ".go": r"func\b[^\n{]*?",
    ".rs": r"\bfn\s+",
    ".java": r"[\w<>\[\],\s]+\s",
    ".ts": r"(?:function\s+|\b)",
    ".tsx": r"(?:function\s+|\b)",
    ".js": r"(?:function\s+|\b)",
    ".jsx": r"(?:function\s+|\b)",
}


def _is_python(rel: str) -> bool:
    return rel.endswith(".py")


def _declares(path: Path, name: str) -> bool:
    """A non-Python file declares a function or method `name` (Go `func (r *T) name(`, Rust `fn name<..>(`)."""
    kw = DEF_KW.get(path.suffix, r"\b")
    return re.search(kw + rf"\b{re.escape(name)}\s*[(<\[]", path.read_text(errors="replace")) is not None


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s)


def check(task: dict, root: Path) -> tuple[list[str], list[str]]:
    """Errors (the task is wrong) and warnings (worth a look) for one task, against an export of its subject."""
    items = task["truth"]["items"]
    errs, warns, backed = [], [], set()
    for ev in task["truth"].get("evidence") or []:
        e, w, b = _check_evidence(task, ev, root)
        errs, warns, backed = errs + e, warns + w, backed | b
    errs += [f"truth item without evidence: {it}" for it in dict.fromkeys(items) if it not in backed]
    warns += _answers_named(task)
    errs += [f"truth item is not a def in its file: {it}" for it in items if not _is_declared(root, it)]
    return errs, warns


def _check_evidence(task: dict, ev: str, root: Path) -> tuple[list[str], list[str], set[str]]:
    """One evidence line: (errors, warnings, the truth items it backs)."""
    text = ev.strip().strip('"')
    m = EV_RE.search(text)
    if not m:
        return [], [f"unparsed evidence: {ev[:90]}"], set()
    rel, line = m["path"], int(m["line"])
    if not (root / rel).exists():
        return [f"evidence file missing: {rel}"], [], set()
    src = (root / rel).read_text(errors="replace").splitlines()
    if not 1 <= line <= len(src):
        return [f"evidence line out of range: {rel}:{line}"], [], set()
    backs = _python_backed if _is_python(rel) else _arrow_backed
    errs, backed = backs(task["truth"]["items"], root, rel, line, src, text)
    return _quote_errors(task, text, m, src) + errs, [], backed


def _quoted_code(rest: str) -> str:
    """The code an evidence line quotes: its text without the trailing `(Symbol ...)` note."""
    code = re.sub(r"\s*\([^()]*\)\s*$", "", rest).strip()
    return code.split(" (")[0] if " (" in code and code.endswith(")") else code


def _quote_errors(task: dict, text: str, m: re.Match, src: list[str]) -> list[str]:
    """The quoted code must start the cited line, or appear in it or the next 2 lines (multi-line statements).
    Prose evidence (dead-code reasons, a sentence before the path) quotes no code."""
    code = _quoted_code(m["rest"])
    snippet = _norm(code)[:40].rstrip(".")
    line = int(m["line"])
    prose = task["class"] == "is-dead" or (m.start() > 0 and not text[: m.start()].strip(" -"))
    if not snippet or prose or _norm(src[line - 1]).startswith(snippet[: max(8, min(len(snippet), 30))]):
        return []
    if snippet[:20] in _norm(" ".join(src[line - 1 : line + 2])):
        return []
    return [f"evidence code does not match {m['path']}:{line}: {code[:60]!r} vs {src[line - 1].strip()[:60]!r}"]


def _python_backed(items: list[str], root: Path, rel: str, line: int, src: list[str], text: str) -> tuple[list[str], set[str]]:
    """Python: the line backs an item when it lies in the item's def (or, at module level, assigns the item)."""
    enc = enclosing(root, rel, line)

    def backs(p: Item) -> bool:
        if enc == f"{rel}:{p.symbol}" or _inside(root, rel, p.symbol, line):
            return True
        return enc.endswith(":<module>") and (
            p.symbol == "<module>" or re.match(rf"\s*{re.escape(p.symbol)}\s*[:=]", src[line - 1]) is not None
        )

    return [], {it for it in items if _in_file(it, rel) and (p := parse_item(it)) is not None and backs(p)}


def _arrow_backed(items: list[str], root: Path, rel: str, line: int, src: list[str], text: str) -> tuple[list[str], set[str]]:
    """Outside Python: the line backs its `(Caller -> Callee)` caller, once the callee's name is shown on it."""
    arrow = ARROW_RE.search(text)
    if not arrow:
        return [f"evidence without (Caller -> Callee): {rel}:{line}"], set()
    callee_qual = arrow["callee"].strip()
    callee = callee_qual.split(".")[-1]
    shown = _callee_shown(callee, root, Path(rel).suffix, src[line - 1], _constructor_calls(callee_qual))
    errs = [] if shown else [f"callee {callee!r} is not on {rel}:{line}: {src[line - 1].strip()[:60]!r}"]
    # named as the scorer names both sides: `TypeInfo.ts:TypeInfo.enter` is `enter`, the class being the file's stem
    caller = parse_item(f"{rel}:{arrow['caller'].strip()}")
    parsed = {it: parse_item(it) for it in items if _in_file(it, rel)}
    return errs, {it for it, p in parsed.items() if caller is not None and p is not None and p.symbol == caller.symbol}


SUPER_THIS_CALL = re.compile(r"\b(?:super|this)\s*\(")  # only a call: `this.x = 1` calls nothing


def _constructor_calls(qual: str) -> tuple[re.Pattern[str], ...]:
    """Other ways a line shows a call of a constructor: Java's `Foo.Foo` and TypeScript's `Foo.constructor` are called
    as `new Foo(..)` (the class name, type arguments allowed), or as `super(..)` / `this(..)` from another
    constructor, where the words count only when a call follows."""
    parts = qual.split(".")
    if len(parts) < 2 or parts[-1] not in (parts[-2], "constructor"):
        return ()
    return re.compile(rf"\b{re.escape(parts[-2])}\b"), SUPER_THIS_CALL


def _callee_shown(callee: str, root: Path, suffix: str, text: str, also: tuple[re.Pattern[str], ...] = ()) -> bool:
    """The line names the callee or a name the subject's alias declarations give it, or matches one of ``also``."""
    names = {callee} | _aliases(root, suffix).get(callee, frozenset())
    return any(re.search(rf"\b{re.escape(n)}\b", text) for n in names) or any(p.search(text) for p in also)


@functools.cache
def _aliases(root: Path, suffix: str) -> dict[str, frozenset[str]]:
    """{name: its aliases} from the subject's alias declarations in files of one suffix. A Rust re-export such as
    `use version::{generate_pcre2 as generate_version_pcre2};`, or graphql-js's
    `import { printForError as print } from '../language/printer';`, makes calls show only the alias, and the oracle
    (rust-analyzer, the TypeScript checker) rightly names the real function. Only those declarations count, never
    `x as u32` casts or `as Type` assertions; installed dependencies (node_modules) are not the subject."""
    decl = ALIAS_DECL.get(suffix)
    if decl is None:
        return {}
    aliases: dict[str, set[str]] = defaultdict(set)
    for f in root.rglob(f"*{suffix}"):
        if "node_modules" in f.parts:
            continue
        for d in decl.findall(f.read_text(errors="replace")):
            for name, alias in ALIAS_RE.findall(d):
                aliases[name].add(alias)
    return {k: frozenset(v) for k, v in aliases.items()}


def _in_file(item: str, rel: str) -> bool:
    p = parse_item(item)
    return p is not None and p.path == rel


def _answers_named(task: dict) -> list[str]:
    """A localization question that names one of its answers is too easy to measure anything (a warning: some
    issues do)."""
    if task["class"] != "localization":
        return []
    names = [_short_name(it) for it in task["truth"]["items"]]
    return [
        f"localization question names an answer: {n}"
        for n in names
        if n and n not in {"<module>", "__init__"} and re.search(rf"\b{re.escape(n)}\b", task["question"])
    ]


def _short_name(item: str) -> str:
    p = parse_item(item)
    return p.symbol.split(".")[-1] if p else ""


def _is_declared(root: Path, item: str) -> bool:
    """A truth item names a real def of its file (an unparsable item is reported elsewhere, by the scorer)."""
    p = parse_item(item)
    if p is None:
        return True
    if not _is_python(p.path):
        return (root / p.path).exists() and _declares(root / p.path, p.symbol.split(".")[-1])
    return (
        p.symbol == "<module>" or any(q == p.symbol for _, _, q in _spans(str(root / p.path))) or p.symbol in _module_names(root / p.path)
    )


def _module_names(path: Path) -> set[str]:
    import ast

    names = set()
    for n in ast.parse(path.read_text(errors="replace")).body:
        for t in n.targets if isinstance(n, ast.Assign) else [n.target] if isinstance(n, ast.AnnAssign) else []:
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
