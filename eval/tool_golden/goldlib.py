"""Shared helpers for the per-tool golden-answer eval: AST index of a repo, import resolution, reply parsing, scoring.

Nothing here reads code-intel's graph: the truth side is the Python AST (and, in build_golden.py, pyright).
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

KINDS = ("Function", "Method", "Class")


@dataclass
class Def:
    rel: str
    qual: str
    kind: str  # Function | Method | Class
    line: int  # the `def` / `class` line
    first: int  # first line incl. decorators
    end: int
    node: ast.AST = field(repr=False)

    @property
    def item(self) -> str:
        return f"{self.rel}:{self.qual}"

    @property
    def sid(self) -> str:
        """code-intel's composite symbol id (file:Qual:Kind)."""
        return f"{self.rel}:{self.qual}:{self.kind}"


class RepoIndex:
    """Every def in every .py file of an export, keyed several ways."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.defs: list[Def] = []
        self.by_item: dict[str, Def] = {}
        self.by_line: dict[tuple[str, int], Def] = {}
        self.trees: dict[str, ast.Module] = {}
        for p in sorted(self.root.rglob("*.py")):
            rel = p.relative_to(self.root).as_posix()
            try:
                tree = ast.parse(p.read_text(errors="replace"))
            except SyntaxError:
                continue
            self.trees[rel] = tree
            self._walk(rel, tree, [], None)
        for d in self.defs:
            self.by_item.setdefault(d.item, d)
            for ln in {d.line, d.first}:
                self.by_line.setdefault((d.rel, ln), d)

    def _walk(self, rel: str, node: ast.AST, stack: list[str], cls: ast.ClassDef | None) -> None:
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                qual = ".".join([*stack, ch.name])
                if isinstance(ch, ast.ClassDef):
                    kind = "Class"
                else:
                    kind = "Method" if isinstance(node, ast.ClassDef) else "Function"
                first = min([ch.lineno] + [d.lineno for d in ch.decorator_list])
                self.defs.append(Def(rel, qual, kind, ch.lineno, first, ch.end_lineno or ch.lineno, ch))
                self._walk(rel, ch, [*stack, ch.name], ch if isinstance(ch, ast.ClassDef) else cls)
            else:
                self._walk(rel, ch, stack, cls)

    def enclosing(self, rel: str, line: int) -> str | None:
        """path:Qual of the innermost def covering ``line`` (a def's own line or decorator line maps to the def)."""
        d = self.by_line.get((rel, line))
        if d:
            return d.item
        best = None
        for d in self.defs:
            if d.rel == rel and d.first <= line <= d.end and (best is None or d.first >= best.first):
                best = d
        return best.item if best else None


# ------------------------------------------------------------------ module names and import resolution


def module_of(root: Path, rel: str) -> str | None:
    """Dotted module name of a file: the path from the parent of its top-level package."""
    p = Path(rel)
    parts = list(p.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    # walk up while the directory is a package
    d = (root / rel).parent
    depth = 0
    while (d / "__init__.py").exists() and d != root:
        depth += 1
        d = d.parent
    if depth == 0:
        return None
    pkg_parts = list(Path(rel).parent.parts)[-depth:]
    tail = [] if Path(rel).name == "__init__.py" else [Path(rel).stem]
    return ".".join(pkg_parts + tail)


class Modules:
    def __init__(self, idx: RepoIndex):
        self.idx = idx
        self.mod2rel: dict[str, str] = {}
        self.rel2mod: dict[str, str] = {}
        for rel in idx.trees:
            m = module_of(idx.root, rel)
            if m:
                self.mod2rel.setdefault(m, rel)
                self.rel2mod[rel] = m

    def _abs(self, rel: str, module: str | None, level: int) -> str | None:
        if level == 0:
            return module
        me = self.rel2mod.get(rel)
        if me is None:
            return None
        base = me.split(".") if rel.endswith("__init__.py") else me.split(".")[:-1]
        if level > 1:
            base = base[: len(base) - (level - 1)]
        return ".".join(base + ([module] if module else []))

    @lru_cache(maxsize=None)  # noqa: B019 UP033 -- one Modules per fixture run, lives as long as the index
    def imports(self, rel: str) -> tuple[dict, dict, set]:
        """(name -> (module, attr) from `from M import attr as name`, alias -> module from `import M as alias`,
        set of repo modules this file imports in any form)."""
        names, aliases, mods = {}, {}, set()
        for n in ast.walk(self.idx.trees[rel]):
            if isinstance(n, ast.ImportFrom):
                m = self._abs(rel, n.module, n.level)
                if not m:
                    continue
                for a in n.names:
                    names[a.asname or a.name] = (m, a.name)
                    sub = f"{m}.{a.name}"
                    if sub in self.mod2rel:  # `from pkg import submodule`
                        mods.add(sub)
                if m in self.mod2rel:
                    mods.add(m)
            elif isinstance(n, ast.Import):
                for a in n.names:
                    aliases[a.asname or a.name.split(".")[0]] = a.name if a.asname else a.name.split(".")[0]
                    if a.name in self.mod2rel:
                        mods.add(a.name)
        return names, aliases, mods

    def resolve_class(self, module: str, name: str, depth: int = 0) -> str | None:
        """path:Qual of the class `name` as seen from module `module` (follows re-exports)."""
        rel = self.mod2rel.get(module)
        if rel is None or depth > 6:
            return None
        d = self.idx.by_item.get(f"{rel}:{name}")
        if d and d.kind == "Class":
            return d.item
        names, _, _ = self.imports(rel)
        if name in names:
            m, attr = names[name]
            return self.resolve_class(m, attr, depth + 1)
        return None

    def base_of(self, rel: str, expr: ast.expr) -> str | None | bool:
        """Resolve a class base expression: path:Qual, None (external / builtin), or False (unresolvable)."""
        if isinstance(expr, ast.Subscript):  # Generic[T], t.Generic[...]
            expr = expr.value
        if isinstance(expr, ast.Name):
            d = self.idx.by_item.get(f"{rel}:{expr.id}")
            if d and d.kind == "Class":
                return d.item
            names, _, _ = self.imports(rel)
            if expr.id in names:
                m, attr = names[expr.id]
                if m.split(".")[0] not in {x.split(".")[0] for x in self.mod2rel}:
                    return None  # an external package
                r = self.resolve_class(m, attr)
                return r if r else False
            return None  # a builtin or a name defined dynamically: not a repo class
        if isinstance(expr, ast.Attribute) and isinstance(expr.value, ast.Name):
            _, aliases, _ = self.imports(rel)
            names, _, _ = self.imports(rel)
            mod = aliases.get(expr.value.id)
            if mod is None and expr.value.id in names:
                m, attr = names[expr.value.id]
                mod = f"{m}.{attr}"
            if mod is None:
                return None
            if mod.split(".")[0] not in {x.split(".")[0] for x in self.mod2rel}:
                return None
            r = self.resolve_class(mod, expr.attr)
            return r if r else False
        return False


# ------------------------------------------------------------------ reply parsing

_ID = re.compile(r"([\w./-]+\.py):([A-Za-z_<][\w.<>-]*):(Function|Method|Class|File)\b")
_PATH_LINE = re.compile(r"([\w./-]+\.py):(\d+)")
_NAME_PATH = re.compile(r"(?:^|\s)(?:\d+\.\s+)?([A-Za-z_][\w.]*)\s+\[([\w./-]+\.py)(?::(\d+))?\]")


def sections(text: str, want: tuple[str, ...]) -> str:
    """The text of the markdown sections whose `##` header contains one of ``want`` (case-insensitive);
    the whole text when there is no such header."""
    out, keep, found = [], False, False
    for ln in text.splitlines():
        if ln.startswith("## "):
            keep = any(w.lower() in ln.lower() for w in want)
            found |= keep
            continue
        if keep:
            out.append(ln)
    return "\n".join(out) if found else text


def parse_items(text: str, idx: RepoIndex, keep_files: bool = False) -> tuple[list[str], int]:
    """Symbols named in a reply, in order of appearance, as path:Qual; and how many file-only items it listed.
    With ``keep_files`` a file id (path:name.py:File) is kept as path:name.py."""
    seen: list[str] = []
    files = 0

    def add(it: str | None) -> None:
        if it and it not in seen:
            seen.append(it)

    for ln in text.splitlines():
        hit = False
        for m in _ID.finditer(ln):
            hit = True
            if m.group(3) == "File":
                files += 1
                if keep_files:
                    add(f"{m.group(1)}:{m.group(2)}")
            else:
                add(f"{m.group(1)}:{m.group(2)}")
        if hit:
            continue
        m = _NAME_PATH.search(ln)
        if m:
            name, rel, line = m.group(1), m.group(2), m.group(3)
            if line:
                add(idx.enclosing(rel, int(line)))
            elif name.endswith(".py"):
                files += 1
            else:  # name [path] without a line: the def of that name in that file
                cands = [d for d in idx.defs if d.rel == rel and (d.qual == name or d.qual.endswith("." + name))]
                if len(cands) == 1:
                    add(cands[0].item)
            continue
        for m in _PATH_LINE.finditer(ln):
            add(idx.enclosing(m.group(1), int(m.group(2))))
    return seen, files


def ranked_hits(text: str, idx: RepoIndex) -> list[str]:
    """Search results in rank order as path:Qual (numbered lines first; otherwise any symbol mention)."""
    out: list[str] = []
    for ln in text.splitlines():
        if not re.match(r"\s*\d+\.\s", ln):
            continue
        items, _ = parse_items(ln, idx)
        out.append(items[0] if items else "")
    if not any(out):
        out, _ = parse_items(text, idx)
    return out


# ------------------------------------------------------------------ scoring


def in_scope(item: str, scope: list[str]) -> bool:
    rel = item.split(":", 1)[0]
    return (not scope or any(rel.startswith(p) for p in scope)) and "/tests/" not in "/" + rel


def prf(pred: list[str], truth: list[str]) -> dict:
    p, t = set(pred), set(truth)
    tp = len(p & t)
    prec = tp / len(p) if p else (1.0 if not t else 0.0)
    rec = tp / len(t) if t else 1.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    return {"precision": prec, "recall": rec, "f1": f1, "tp": tp, "n_pred": len(p), "n_truth": len(t)}


def score(q: dict, text: str, idx: RepoIndex) -> dict:
    """Score one reply against its golden answer. ``metric`` is the headline number in [0, 1]."""
    op = q["op"]
    scope = q.get("scope") or []
    target = f"{q['target']['path']}:{q['target']['qual']}" if q.get("target") else None
    if op == "find":
        hits = ranked_hits(text, idx)
        truth = q["truth"][0]
        rank = next((i + 1 for i, h in enumerate(hits) if h == truth), None)
        return {
            "metric": 1.0 if rank == 1 else 0.0,
            "hit1": rank == 1,
            "hit5": bool(rank and rank <= 5),
            "rr": 1.0 / rank if rank else 0.0,
            "rank": rank,
            "n_results": len(hits),
        }
    if op == "callers":
        text = sections(text, ("caller",))
    elif op == "callees":
        text = sections(text, ("callee",))
    items, files = parse_items(text, idx, keep_files=op == "cypher")
    items = [i for i in items if i != target and in_scope(i, scope)]
    if op == "impact":
        k = int(q.get("k", 10))
        at_k = prf(items[:k], q["truth"])
        at_k["recall"] = at_k["tp"] / min(k, len(q["truth"])) if q["truth"] else 1.0
        p, r = at_k["precision"], at_k["recall"]
        at_k["f1"] = 2 * p * r / (p + r) if p + r else 0.0
        return {
            "metric": at_k["f1"],
            **{f"{a}_at_k": b for a, b in at_k.items()},
            "f1_set": prf(items, q["truth"])["f1"],
            "file_items": files,
            "pred": items[:50],
        }
    s = prf(items, q["truth"])
    return {"metric": s["f1"], **s, "exact": s["f1"] == 1.0, "file_items": files, "pred": items[:50]}
