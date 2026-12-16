"""Every place a symbol is used: the graph's call edges joined with a word search of the source, each hit classified.

Why: an agent asked "who calls X" or "what must change if X goes" either greps, and then cannot tell ``ctx.fail(``
from ``self.fail(`` without reading each line, or asks the graph, and then trusts a list that misses what the graph
cannot see (a nested function, a dynamic call, a file the graph does not index). In our agent A/B runs, every impact
answer that used the graph and lost did so by copying the graph's list as complete. ``sites`` gives the union in one
call, with every text hit put in one class and nothing dropped:

- ``calls-target``: the graph resolves the call on this line (or the only same-name call of this def) to the target;
- ``calls-other``: the graph resolves it to a different symbol with the same name (it is named);
- ``unresolved-call``: it looks like a call, and the graph has no edge for it: read the line;
- ``decorator``, ``import``, ``definition``, ``reference`` (a use that is not a call), ``name-string`` (a string literal
  that is exactly the name: ``getattr``, a registry, a config key), ``text`` (prose in a string or comment),
  ``unindexed`` (a file the graph does not cover: docs, config, other languages);
- ``graph-only``: the graph has a call into the target from a def with no text hit of any name (an alias or a dynamic
  call).

The enclosing def of a Python hit comes from the source (``ast``), so a call inside a nested function is credited to
the nested function, even when the graph credits the outer one.
"""

from __future__ import annotations

import ast
import io
import json
import os
import re
import subprocess
import tokenize
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

#: Edge types that make the source depend on the target, as ``callers`` reads them.
DEPENDENT_EDGES = ("CALLS", "EXTENDS", "IMPLEMENTS", "IMPORTS", "USES_TYPE")
#: Directories never searched (build output, dependencies, the graph itself).
SKIP_DIRS = frozenset(
    {
        ".git",
        ".code-intel",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        "dist",
        "build",
        "target",
        ".idea",
        ".vscode",
    }
)
MAX_FILE_BYTES = 2_000_000
CLASSES = (
    "calls-target",
    "calls-other",
    "unresolved-call",
    "decorator",
    "import",
    "definition",
    "reference",
    "name-string",
    "text",
    "unindexed",
)
_IMPORT_LINE = re.compile(r"^\s*(from\s+\S+\s+import\b|import\b|export\s+\{|export\s+\*|use\s|#include\b|require\()")
_COMMENT_PREFIX = re.compile(r"^\s*(#|//|/\*|\*|--|<!--)")


@dataclass
class Hit:
    path: str
    line: int
    code: str  # the line, stripped and cut
    cls: str  # one of CLASSES
    name: str  # which searched name matched
    enclosing: str = ""  # innermost def or class around the hit ("Class.method", "outer.inner"); "" at module level
    is_test: bool = False
    resolved_to: str = ""  # node id the graph resolves this call to (calls-target / calls-other)
    how: str = ""  # "edge at this line" | "the def's only call of this name" | ""
    note: str = ""


@dataclass
class GraphOnly:
    caller: str  # node id
    path: str
    line: int | None
    via: str
    is_test: bool


@dataclass
class Sites:
    target: dict[str, Any]
    names: list[str]
    hits: list[Hit] = field(default_factory=list)
    graph_only: list[GraphOnly] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def by_class(self, include_tests: bool = True) -> dict[str, list[Hit]]:
        out: dict[str, list[Hit]] = {c: [] for c in CLASSES}
        for h in self.hits:
            if include_tests or not h.is_test:
                out[h.cls].append(h)
        return out

    def callers(self, include_tests: bool = False) -> list[str]:
        """The enclosing defs of the graph-confirmed calls (the answer to "who calls the target directly")."""
        seen: dict[str, None] = {}
        for h in self.hits:
            if h.cls in ("calls-target", "decorator") and h.resolved_to == self.target.get("id") and h.enclosing:
                if include_tests or not h.is_test:
                    seen.setdefault(f"{h.path}:{h.enclosing}", None)
        return list(seen)

    def open_items(self, include_tests: bool = False) -> int:
        """Hits the agent still has to decide by reading: unresolved calls, non-call references and graph-only calls."""
        n = sum(1 for h in self.hits if h.cls in ("unresolved-call", "reference", "name-string") and (include_tests or not h.is_test))
        return n + sum(1 for g in self.graph_only if include_tests or not g.is_test)

    def as_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "names": self.names,
            "counts": {c: len(v) for c, v in self.by_class().items()} | {"graph-only": len(self.graph_only)},
            "callers": self.callers(include_tests=True),
            "hits": [asdict(h) for h in self.hits],
            "graph_only": [asdict(g) for g in self.graph_only],
            "notes": self.notes,
        }


# ------------------------------------------------------------------------------------------------ source helpers


def is_test_path(path: str) -> bool:
    parts = path.split("/")
    name = parts[-1]
    return (
        name.startswith("test_")
        or name.endswith(("_test.py", "_test.go", ".test.ts", ".test.tsx", ".test.js", ".spec.ts", ".spec.js", "Test.java", "Tests.java"))
        or name == "conftest.py"
        or any(p in ("tests", "test", "__tests__", "testing") for p in parts[:-1])
    )


def text_hits(root: Path, names: list[str]) -> list[tuple[str, int, int, str, str]]:
    """(path, line, column, line text, name) for every whole-word match of any name, in tracked files when the root is
    a git work tree (``git grep``), else in every text file under it."""
    pattern = re.compile(r"\b(" + "|".join(re.escape(n) for n in names) + r")\b")
    files = _git_files(root)
    if files is None:
        files = _walk_files(root)
    out: list[tuple[str, int, int, str, str]] = []
    for rel in files:
        p = root / rel
        try:
            if p.stat().st_size > MAX_FILE_BYTES:
                continue
            data = p.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:8192]:
            continue
        text = data.decode("utf-8", errors="replace")
        if not pattern.search(text):
            continue
        for i, line in enumerate(text.splitlines(), 1):
            for m in pattern.finditer(line):
                out.append((rel, i, m.start(), line, m.group(1)))
    return out


def _git_files(root: Path) -> list[str] | None:
    try:
        res = subprocess.run(
            ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"], cwd=root, capture_output=True, timeout=60, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    files = [f for f in res.stdout.decode("utf-8", errors="replace").split("\0") if f]
    return [f for f in files if not (set(f.split("/")[:-1]) & SKIP_DIRS)]


def _walk_files(root: Path) -> list[str]:
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".code-intel"))
        for f in sorted(filenames):
            out.append(os.path.relpath(os.path.join(dirpath, f), root).replace(os.sep, "/"))
    return out


@dataclass
class _PyFile:
    defs: list[tuple[int, int, str, str]]  # (start, end, dotted name, kind) of every def and class
    text_spans: dict[int, list[tuple[int, int, str]]]  # line -> [(col start, col end, literal value or "")]
    def_lines: dict[int, str]  # line of a def/class keyword -> its name


def _py_index(text: str) -> _PyFile | None:
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return None
    defs: list[tuple[int, int, str, str]] = []
    def_lines: dict[int, str] = {}

    def visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = f"{prefix}.{child.name}" if prefix else child.name
                start = min([child.lineno, *(d.lineno for d in child.decorator_list)])
                defs.append((start, child.end_lineno or child.lineno, name, "class" if isinstance(child, ast.ClassDef) else "def"))
                def_lines[child.lineno] = child.name
                visit(child, name)
            else:
                visit(child, prefix)

    visit(tree, "")
    spans: dict[int, list[tuple[int, int, str]]] = defaultdict(list)
    try:
        for tok in tokenize.generate_tokens(io.StringIO(text).readline):
            if tok.type in (tokenize.STRING, tokenize.COMMENT) or tok.type == getattr(tokenize, "FSTRING_MIDDLE", -1):
                (sl, sc), (el, ec) = tok.start, tok.end
                value = _literal(tok.string) if tok.type == tokenize.STRING and sl == el else ""
                for ln in range(sl, el + 1):
                    spans[ln].append((sc if ln == sl else 0, ec if ln == el else 10**9, value))
    except (tokenize.TokenError, IndentationError, SyntaxError):
        pass
    return _PyFile(defs, dict(spans), def_lines)


def _literal(token: str) -> str:
    """The value of a one-line string token, or "" when it is not a plain literal."""
    try:
        value = ast.literal_eval(token)
    except (ValueError, SyntaxError, MemoryError, RecursionError):
        return ""
    return value if isinstance(value, str) else ""


def _quoted_value(line: str, col: int) -> str:
    """For non-Python files: the quoted literal around the column, or ""."""
    for q in ('"', "'", "`"):
        i = line.rfind(q, 0, col)
        j = line.find(q, col)
        if i != -1 and j != -1 and (line[:i].count(q) - line[:i].count("\\" + q)) % 2 == 0:
            return line[i + 1 : j]
    return ""


def _names_itself(value: str, nm: str) -> bool:
    """A literal that IS the name ("total", "pkg.mod.total", "mod:total"), as getattr, registries and configs use."""
    v = value.strip()
    return v == nm or v.endswith(("." + nm, ":" + nm, "/" + nm))


def _innermost(defs: list[tuple[int, int, str, str]], line: int) -> str:
    best: tuple[int, str] | None = None
    for start, end, name, _kind in defs:
        if start <= line <= end and (best is None or end - start < best[0]):
            best = (end - start, name)
    return best[1] if best else ""


def _in_quotes(line: str, col: int) -> bool:
    """Crude for non-Python files: an odd number of unescaped quotes of one kind before the column."""
    before = line[:col]
    for q in ('"', "'", "`"):
        if (before.count(q) - before.count("\\" + q)) % 2 == 1:
            return True
    return False


# ------------------------------------------------------------------------------------------------ graph helpers


def _node(adapter: Any, node_id: str) -> dict[str, Any]:
    if node_id.startswith("name:"):  # name mode: no graph node, just a word (a flag key, a config key, a string)
        return {"id": "", "name": node_id[len("name:") :], "kind": "name"}
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.id = $id RETURN n.id, n.name, n.kind, n.file_path, n.start_line, n.end_line, "
        "n.is_test, n.qualified_name",
        {"id": node_id},
    )
    if not rows:
        return {"id": node_id, "name": node_id.rsplit(":", 2)[-2] if node_id.count(":") >= 2 else node_id}
    r = rows[0]
    return {
        "id": r[0],
        "name": r[1],
        "kind": r[2],
        "file_path": r[3],
        "start_line": r[4],
        "end_line": r[5],
        "is_test": bool(r[6]),
        "qualified_name": r[7] or "",
    }


def _edge_line(metadata: Any) -> int | None:
    if not metadata:
        return None
    try:
        meta = json.loads(metadata) if isinstance(metadata, str) else dict(metadata)
    except (TypeError, ValueError):
        return None
    line = meta.get("call_line") or meta.get("source_line") or meta.get("line")
    return int(line) if isinstance(line, (int, float)) else None


def _source_extensions() -> frozenset[str]:
    try:
        from pipeline.languages import all_extensions

        return frozenset(all_extensions()) | {".py", ".pyi"}
    except Exception:  # noqa: BLE001 - a broken plug-in must not stop a text search
        return frozenset({".py", ".pyi", ".ts", ".tsx", ".js", ".jsx", ".go", ".rs", ".java"})


def _graph_files(adapter: Any) -> set[str]:
    """Source files the graph parsed: a File node with a parsed language's extension (a YAML or Markdown file can have
    a File node too, but no symbols or call edges, so its hits are text)."""
    exts = _source_extensions()
    rows = adapter.query("MATCH (n:CodeNode) WHERE n.kind = 'File' RETURN n.file_path")
    return {r[0] for r in rows if r[0] and os.path.splitext(r[0])[1] in exts}


def _graph_defs(adapter: Any, path: str) -> list[tuple[int, int, str, str]]:
    rows = adapter.query(
        "MATCH (n:CodeNode) WHERE n.file_path = $f AND n.start_line IS NOT NULL AND n.end_line IS NOT NULL "
        "AND n.kind <> 'File' RETURN n.start_line, n.end_line, n.id, n.kind",
        {"f": path},
    )
    return [(int(r[0]), int(r[1]), r[2], r[3]) for r in rows]


def _short(node_id: str) -> str:
    """``path:Class.method:Kind`` -> ``Class.method``."""
    parts = node_id.split(":")
    return parts[-2] if len(parts) >= 3 else node_id


# ------------------------------------------------------------------------------------------------ the join


def find_sites(adapter: Any, node_id: str, root: Path, aliases: list[str] | None = None, follow_import_aliases: bool = True) -> Sites:
    """Join the graph's edges into ``node_id`` (and into every symbol sharing its name) with a whole-word search of
    the source under ``root``; classify every hit."""
    target = _node(adapter, node_id)
    name = str(target.get("name") or "")
    wanted: list[str] = [name, *(aliases or [])]
    names: list[str] = [n for n in dict.fromkeys(wanted) if n and re.fullmatch(r"\w+", n)]
    res = Sites(target=target, names=names)
    if not names:
        res.notes.append("the target has no plain name to search for; graph edges only")
    # Every dependent edge into any symbol carrying one of the names: the graph's resolution of each same-name call.
    rows = adapter.query(
        "MATCH (c:CodeNode)-[r:CodeRelation]->(t:CodeNode) WHERE (t.name IN $names OR t.id = $id) AND r.type IN $types "
        "RETURN c.id, c.file_path, r.metadata, r.type, t.id, c.is_test",
        {"names": names or [name], "id": str(target.get("id") or ""), "types": list(DEPENDENT_EDGES)},
    )
    by_line: dict[tuple[str, int], set[str]] = defaultdict(set)  # (file, call line) -> resolved targets
    by_caller: dict[str, set[str]] = defaultdict(set)  # caller id -> same-name targets it calls
    into_target: dict[str, tuple[str, int | None, str, bool]] = {}  # caller id -> (file, line, via, is_test)
    for cid, cfile, meta, etype, tid, ctest in rows:
        line = _edge_line(meta)
        if line is not None and cfile:
            by_line[(cfile, line)].add(tid)
        by_caller[cid].add(tid)
        if tid and tid == target.get("id") and cid != tid:
            into_target.setdefault(cid, (cfile or "", line, etype, bool(ctest)))

    indexed = _graph_files(adapter)
    raw = text_hits(root, names) if names else []
    files: dict[str, list[tuple[int, int, str, str]]] = defaultdict(list)
    for path, line, col, text, nm in raw:
        files[path].append((line, col, text, nm))
    if follow_import_aliases and not aliases:
        extra = _import_aliases(raw, names)
        if extra:
            res.names = names + extra
            res.notes.append("also searched import aliases: " + ", ".join(extra))
            for path, line, col, text, nm in text_hits(root, extra):
                files[path].append((line, col, text, nm))

    hit_callers: set[str] = set()
    for path, items in sorted(files.items()):
        hits, callers_here = _classify_file(root, path, items, path in indexed, adapter, target, by_line, by_caller)
        res.hits.extend(hits)
        hit_callers |= callers_here
    for cid, (cfile, line, via, ctest) in sorted(into_target.items()):
        if cid in hit_callers or (cid.endswith(":File") and f"file:{cfile}" in hit_callers):
            continue
        res.graph_only.append(GraphOnly(cid, cfile, line, via, ctest))
    if not indexed:
        res.notes.append("the graph indexes no files: every hit is text only")
    return res


def _import_aliases(raw: list[tuple[str, int, int, str, str]], names: list[str]) -> list[str]:
    out: list[str] = []
    for _path, _line, _col, text, nm in raw:
        if not _IMPORT_LINE.match(text):
            continue
        m = re.search(r"\b" + re.escape(nm) + r"\s+as\s+(\w+)", text)
        if m and m.group(1) not in names and m.group(1) not in out:
            out.append(m.group(1))
    return out


def _classify_file(
    root: Path,
    path: str,
    items: list[tuple[int, int, str, str]],
    indexed: bool,
    adapter: Any,
    target: dict[str, Any],
    by_line: dict[tuple[str, int], set[str]],
    by_caller: dict[str, set[str]],
) -> tuple[list[Hit], set[str]]:
    test = is_test_path(path)
    hits: list[Hit] = []
    callers_here: set[str] = set()
    py: _PyFile | None = None
    if path.endswith((".py", ".pyi")):
        try:
            py = _py_index((root / path).read_text(encoding="utf-8", errors="replace"))
        except OSError:
            py = None
    gdefs = _graph_defs(adapter, path) if indexed else []
    tid = str(target.get("id") or "")
    seen: set[tuple[int, str]] = set()
    for line, col, text, nm in sorted(items):
        code = text.strip()[:160]
        h = Hit(path, line, code, "reference", nm, is_test=test)
        graph_def = _innermost(gdefs, line) if gdefs else ""
        h.enclosing = _innermost(py.defs, line) if py else _short(graph_def) if graph_def else ""
        if graph_def:
            callers_here.add(graph_def)
        after = text[col + len(nm) :]
        before = text[:col]
        literal = ""
        if py:
            spans = [sp for sp in py.text_spans.get(line, []) if sp[0] <= col < sp[1]]
            in_text = bool(spans)
            literal = spans[0][2] if spans else ""
        else:
            in_text = bool(_COMMENT_PREFIX.match(text)) or _in_quotes(text, col)
            literal = _quoted_value(text, col) if in_text and not _COMMENT_PREFIX.match(text) else ""
        if indexed and in_text and literal and _names_itself(literal, nm):
            h.cls = "name-string"
        elif not indexed:
            h.cls = "unindexed"
        elif in_text:
            h.cls = "text"
        elif (py and py.def_lines.get(line) == nm) or (
            re.match(r"^\s*(export\s+)?(async\s+)?(def|class|func|fn|function|interface|type|struct|enum|trait)\b", text)
            and re.search(r"\b(def|class|func|fn|function|interface|type|struct|enum|trait)\s+" + re.escape(nm) + r"\b", text)
        ):
            h.cls = "definition"
            if py and h.enclosing.endswith("." + nm):
                h.enclosing = h.enclosing.rsplit(".", 1)[0]
            elif py and h.enclosing == nm:
                h.enclosing = ""
        elif _IMPORT_LINE.match(text):
            h.cls = "import"
        else:
            call = bool(re.match(r"\s*(\(|<[^>]*>\s*\()", after)) or bool(re.match(r"\s*!?\s*\(", after))
            deco = before.rstrip().endswith("@") or bool(re.match(r"^\s*@[\w.]*$", before))
            targets = by_line.get((path, line), set())
            how = "edge at this line" if targets else ""
            if not targets and graph_def and (call or deco):
                same = by_caller.get(graph_def, set())
                if len(same) == 1:
                    targets, how = same, "the def's only call of this name"
                elif len(same) > 1:
                    h.note = "this def calls " + ", ".join(sorted(_short(t) for t in same)) + "; read the line"
            if targets and (call or deco or tid in targets):
                h.cls = "decorator" if deco else "calls-target" if tid in targets else "calls-other"
                h.resolved_to = tid if tid in targets else sorted(targets)[0]
                h.how = how
                if (
                    py
                    and graph_def
                    and h.enclosing
                    and _short(graph_def) != h.enclosing
                    and h.enclosing.startswith(_short(graph_def) + ".")
                ):
                    h.note = (h.note + "; " if h.note else "") + f"the graph credits the outer def {_short(graph_def)}"
            elif deco:
                h.cls = "decorator"
            elif call:
                h.cls = "unresolved-call"
            else:
                h.cls = "reference"
        if (line, h.cls) in seen:
            continue
        seen.add((line, h.cls))
        if not graph_def:
            callers_here.add(f"file:{path}")
        hits.append(h)
    return hits, callers_here


# ------------------------------------------------------------------------------------------------ rendering

_HEAD = {
    "calls-target": "CALLS THE TARGET (graph-confirmed)",
    "decorator": "DECORATES WITH IT",
    "unresolved-call": "UNRESOLVED CALLS: read each line; the receiver's type decides",
    "reference": "OTHER CODE REFERENCES (passed, assigned, attribute): read for indirect calls",
    "import": "IMPORTS / RE-EXPORTS",
    "definition": "DEFINITIONS of this name",
    "name-string": "STRING LITERALS THAT ARE EXACTLY THE NAME (getattr, registries, config keys): possible dynamic use",
    "text": "IN STRINGS OR COMMENTS",
    "unindexed": "FILES THE GRAPH DOES NOT INDEX (docs, config, other languages)",
}


def render(s: Sites, include_tests: bool = False, limit: int = 40) -> str:
    t = s.target
    loc = f"{t.get('file_path')}:{t.get('start_line')}" if t.get("file_path") else "?"
    groups = s.by_class(include_tests)
    tests_hidden = 0 if include_tests else sum(1 for h in s.hits if h.is_test)
    out = [
        f"sites of {t.get('qualified_name') or t.get('id') or repr(t.get('name'))} ({t.get('kind', '?')}, {loc}); "
        "names searched: " + ", ".join(s.names)
    ]
    total = sum(len(v) for v in groups.values())
    out.append(
        f"{total} text hits classified"
        + (f" (+{tests_hidden} in tests: --tests lists them)" if tests_hidden else "")
        + "; nothing is dropped."
    )
    for note in s.notes:
        out.append(f"note: {note}")
    for cls in ("calls-target", "decorator", "unresolved-call", "reference", "name-string"):
        _section(out, _HEAD[cls], groups[cls], limit)
    other = groups["calls-other"]
    if other:
        by_t: dict[str, list[Hit]] = defaultdict(list)
        for h in other:
            by_t[h.resolved_to].append(h)
        out.append(
            f"\nCALLS ANOTHER SYMBOL WITH THIS NAME ({len(other)}): not the target, per the graph"
            if t.get("id")
            else f"\nCALLS THE GRAPH RESOLVES, by callee ({len(other)})"
        )
        for tgt, hs in sorted(by_t.items(), key=lambda kv: -len(kv[1])):
            defs = sorted({h.enclosing or "<module>" for h in hs})
            more = f", +{len(defs) - 8} more" if len(defs) > 8 else ""
            out.append(f"  -> {_short(tgt)} ({tgt.split(':')[0]}): {len(hs)} lines in {', '.join(defs[:8])}{more}")
    for cls in ("import", "definition", "text", "unindexed"):
        _section(out, _HEAD[cls], groups[cls], limit if cls in ("import", "definition") else min(limit, 8))
    go = [g for g in s.graph_only if include_tests or not g.is_test]
    if go:
        out.append(
            f"\nGRAPH-ONLY ({len(go)}): a {go[0].via} edge into the target from a def with no text hit (alias, dynamic call): read it"
        )
        for g in go[:limit]:
            out.append(f"  {g.path}:{g.line or '?'}  in {_short(g.caller)}  ({g.via})")
    n_open = s.open_items(include_tests)
    out.append("")
    if not t.get("id"):
        out.append(f"Name mode (no graph symbol): {n_open} code line(s) to decide by reading; every hit is listed above.")
        return "\n".join(out) + "\n"
    callers = s.callers(include_tests)
    out.append(f"Direct callers, graph-confirmed ({len(callers)}): " + (", ".join(callers) if callers else "none"))
    out.append(
        f"Open: {n_open} line(s) to decide by reading (unresolved calls, other references, name strings, "
        "graph-only). "
        + ("The caller list is complete for these names." if n_open == 0 else "Until they are decided, the caller list is a lower bound.")
    )
    return "\n".join(out) + "\n"


def _section(out: list[str], head: str, hits: list[Hit], limit: int) -> None:
    if not hits:
        return
    out.append(f"\n{head} ({len(hits)})")
    for h in hits[:limit]:
        where = f"in {h.enclosing}" if h.enclosing else "at module level"
        extra = f"  [{h.note}]" if h.note else ""
        test = " [test]" if h.is_test else ""
        out.append(f"  {h.path}:{h.line}  {where}{test}  {h.code[:100]}{extra}")
    if len(hits) > limit:
        out.append(f"  … {len(hits) - limit} more (--limit)")
