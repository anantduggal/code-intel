"""Claude Code PostToolUse hook for Grep: add the code graph's view of each hit to the agent's context.

Agents grep. In our A/B runs they never called a code-intel MCP tool unprompted. Instead of waiting for them to
adopt one, this hook brings graph answers to the tool they already use. After each Grep it adds:

- for each hit line: the symbol the hit is in, and the callee the graph resolves at that line. This is how
  ``self.fail(`` in ``Choice.convert`` becomes ``ParamType.fail``, not ``Context.fail``.
- for an identifier in the pattern: its definitions, and the callers the graph resolved for each. These include
  calls through ``self``, ``super()`` and subclasses, which grep alone cannot tell apart.

Rules this script keeps:
- **Fast.** Standard library only; it never imports code_intel. It reads the sidecar SQLite index written by
  ``code_intel.agent.grep_index``. Run it as ``python -I -S grep_hook.py --index <path>``.
- **Never wrong about lines.** A hit is annotated from the graph only when its file still matches the indexed size
  and mtime, or else its sha1. In an edited file only the enclosing symbol is given, from a fresh parse.
- **Fresh after rebuilds.** When the graph has been rebuilt since the index was made, a background refresh starts,
  at most one per 10 minutes. None where a link would lead it out of the index's folder: the answer says so.
- **Silent when it has nothing to add**, and silent on any error: a hook must never break the agent's Grep.
- **Bounded output**, at about 3,000 characters.

``CODE_INTEL_HOOK_LOG=<file>`` appends one JSON line per call (latency, hits, size), for measurement. It is off by
default.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time

MAX_HITS = 80  # hit lines examined
MAX_HIT_LINES = 40  # hit lines annotated
MAX_CHARS = 3000
MAX_IDENTS = 3
MAX_DEFS = 4
MAX_CALLERS = 8
MAX_AST_FILES = 3  # edited files given a fresh parse per call
REFRESH_EVERY_S = 600

HIT = re.compile(r"^(.+?):(\d+):")
STOP = {
    "def",
    "class",
    "self",
    "cls",
    "import",
    "from",
    "return",
    "async",
    "await",
    "lambda",
    "None",
    "True",
    "False",
    "and",
    "not",
    "for",
    "with",
    "yield",
    "raise",
    "except",
    "elif",
    "else",
    "while",
    "pass",
    "print",
    "super",
}


def idents(pattern: str) -> list[str]:
    """Identifiers a regex pattern names (``\\.fail\\(`` -> fail, ``def (get|set)_value`` -> none: too short)."""
    p = re.sub(r"\\[a-zA-Z]", " ", pattern or "")  # \b \s \w \d ...
    p = re.sub(r"\\.", " ", p)
    out: list[str] = []
    for t in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", p):
        if len(t) >= 3 and t not in STOP and t not in out:
            out.append(t)
    return out


class Index:
    def __init__(self, path: str, root: str):
        self.con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        self.meta = dict(self.con.execute("SELECT k, v FROM meta"))
        self.root = root
        self._fresh: dict[str, bool | None] = {}

    def fresh(self, rel: str) -> bool | None:
        """True: the file matches the graph; False: edited since; None: not a file the graph indexed."""
        if rel in self._fresh:
            return self._fresh[rel]
        row = self.con.execute("SELECT size, mtime_ns, sha1 FROM files WHERE path = ?", (rel,)).fetchone()
        ok: bool | None
        if row is None:
            ok = None
        else:
            try:
                st = os.stat(os.path.join(self.root, rel))
                if st.st_size != row[0]:
                    ok = False
                elif st.st_mtime_ns == row[1]:
                    ok = True
                else:
                    import hashlib

                    with open(os.path.join(self.root, rel), "rb") as fh:
                        ok = hashlib.sha1(fh.read()).hexdigest() == row[2]
            except OSError:
                ok = False
        self._fresh[rel] = ok
        return ok

    def enclosing(self, rel: str, line: int):
        return self.con.execute(
            "SELECT qual, kind, start, sid FROM defs WHERE path = ? AND start <= ? AND end >= ? ORDER BY start DESC LIMIT 1",
            (rel, line, line),
        ).fetchone()

    def callees(self, rel: str, line: int) -> list[str]:
        return [
            r[0]
            for r in self.con.execute(
                "SELECT DISTINCT callee_qual FROM calls WHERE path = ? AND line = ? ORDER BY callee_qual", (rel, line)
            )
        ]

    def n_callers(self, sid: str) -> int:
        r = self.con.execute("SELECT n_callers FROM names WHERE sid = ?", (sid,)).fetchone()
        return int(r[0]) if r else 0


def _ast_enclosing(root: str, rel: str, lines: list[int]) -> dict[int, str]:
    """Fresh innermost def per line, for a file edited since the graph was built. None for one behind a symbolic link:
    it may lead out of the repository, and this script cannot import what tells (pipeline.scan.leads_out)."""
    import ast

    path = root
    for part in rel.split("/"):
        path = os.path.join(path, part)
        if os.path.islink(path):
            return {}
    try:
        with open(path, encoding="utf-8", errors="replace") as fh:
            tree = ast.parse(fh.read())
    except (OSError, SyntaxError, ValueError):
        return {}
    spans: list[tuple[int, int, str]] = []

    def walk(node, stack):
        for ch in ast.iter_child_nodes(node):
            if isinstance(ch, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                q = [*stack, ch.name]
                first = min([ch.lineno] + [d.lineno for d in ch.decorator_list])
                spans.append((first, ch.end_lineno or ch.lineno, ".".join(q)))
                walk(ch, q)
            else:
                walk(ch, stack)

    walk(tree, [])
    out = {}
    for ln in lines:
        best = None
        for a, b, q in spans:
            if a <= ln <= b and (best is None or a >= best[0]):
                best = (a, q)
        if best:
            out[ln] = best[1]
    return out


def _rel(path: str, cwd: str, root: str) -> str | None:
    full = os.path.normpath(os.path.join(cwd, path))
    rel = os.path.relpath(full, root)
    return None if rel.startswith("..") else rel.replace(os.sep, "/")


def hit_lines(idx: Index, content: str, cwd: str) -> tuple[list[str], dict]:
    by_file: dict[str, list[int]] = {}
    order: list[str] = []
    n = 0
    for raw in content.splitlines():
        m = HIT.match(raw)
        if not m:
            continue
        n += 1
        if n > MAX_HITS:
            break
        rel = _rel(m.group(1), cwd, idx.root)
        if rel is None:
            continue
        if rel not in by_file:
            by_file[rel] = []
            order.append(rel)
        ln = int(m.group(2))
        if ln not in by_file[rel]:
            by_file[rel].append(ln)
    out: list[str] = []
    stats = {"hits": n, "annotated": 0, "stale_files": 0, "resolved": 0}
    ast_files = 0
    for rel in order:
        ok = idx.fresh(rel)
        if ok is None:
            continue
        rows: list[str] = []
        if ok:
            for ln in by_file[rel]:
                enc = idx.enclosing(rel, ln)
                cal = idx.callees(rel, ln)
                if enc and enc[2] == ln:
                    rows.append(f"  {ln}: def {enc[0]} ({idx.n_callers(enc[3])} resolved callers)")
                elif enc or cal:
                    where = f"in {enc[0]}" if enc else "module level"
                    rows.append(f"  {ln}: {where}" + (f" -> calls {', '.join(cal)}" if cal else ""))
                    stats["resolved"] += bool(cal)
        else:
            stats["stale_files"] += 1
            if ast_files < MAX_AST_FILES:
                ast_files += 1
                enc = _ast_enclosing(idx.root, rel, by_file[rel])
                rows = [
                    f"  {ln}: in {enc[ln]} (file edited since the graph was built; callee not resolved)" for ln in by_file[rel] if ln in enc
                ]
        if rows:
            out.append(rel)
            out.extend(rows)
            stats["annotated"] += len(rows)
        if stats["annotated"] >= MAX_HIT_LINES:
            break
    return out, stats


def ident_lines(idx: Index, pattern: str) -> list[str]:
    out: list[str] = []
    for name in idents(pattern)[:8]:
        if len([x for x in out if x.startswith("`")]) >= MAX_IDENTS:
            break
        rows = idx.con.execute(
            "SELECT sid, path, start, kind, n_callers, (path LIKE '%test%') AS t FROM names WHERE name = ? "
            "ORDER BY t, n_callers DESC, path LIMIT ?",
            (name, MAX_DEFS + 1),
        ).fetchall()
        if not rows:
            continue
        total = idx.con.execute("SELECT count(*) FROM names WHERE name = ?", (name,)).fetchone()[0]
        out.append(f"`{name}`: {total} definition(s) in the graph" + (", showing the first {MAX_DEFS}" if total > MAX_DEFS else ""))
        for sid, path, start, kind, n, _t in rows[:MAX_DEFS]:
            qual = sid.rsplit(":", 1)[0][len(path) + 1 :]
            callers = idx.con.execute(
                "SELECT caller_qual, path, min(line) FROM calls WHERE callee = ? GROUP BY caller ORDER BY path, min(line) LIMIT ?",
                (sid, MAX_CALLERS),
            ).fetchall()
            line = f"- {path}:{qual} ({kind}, line {start}): {n} resolved caller(s)"
            if callers:
                line += ": " + "; ".join(f"{cq} ({cp}:{cl})" for cq, cp, cl in callers)
                if n > len(callers):
                    line += f"; +{n - len(callers)} more"
            out.append(line)
    return out


def graph_pickle(db: str) -> str:
    """The graph's pickle for the index's ``db``, found as code_intel.freshness.revisions.graph_dir finds it but
    without importing code_intel: in ``graphs/<rev>/`` when ``CURRENT`` names a revision that exists, else beside
    ``db`` (a legacy state directory, or a ``db`` inside a revision)."""
    folder = os.path.dirname(db)
    try:
        with open(os.path.join(folder, "CURRENT"), encoding="utf-8") as fh:
            rev = os.path.join(folder, "graphs", str(json.load(fh)["rev"]))
        if os.path.isdir(rev):
            folder = rev
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return os.path.join(folder, "graph.pickle")


def link_beside(index_path: str, lock: str) -> str:
    """The first link that could lead a write beside the index elsewhere, else "": as
    code_intel.freshness.revisions.refuse_links finds it, but without importing code_intel. In a folder of another name,
    which the user gave with ``--db``, only our two files are asked."""
    folder = os.path.dirname(os.path.abspath(index_path))
    if os.path.basename(folder) != ".code-intel":
        return next(filter(os.path.islink, (index_path, lock)), "")
    paths = (os.path.join(at, name) for at, folders, files in os.walk(folder) for name in folders + files)
    return folder if os.path.islink(folder) else next(filter(os.path.islink, paths), "")


def maybe_refresh(idx: Index, index_path: str) -> str:
    """Start a background refresh if the graph was rebuilt after the index was made; what to say about it, or ""."""
    m = idx.meta
    try:
        st = os.stat(graph_pickle(m["db"]))
    except (OSError, KeyError):
        return ""
    if f"{st.st_size}:{st.st_mtime_ns}" == m.get("graph_stamp"):
        return ""
    lock = os.path.splitext(index_path)[0] + ".refreshing"
    if link := link_beside(index_path, lock):
        return f"(the graph was rebuilt, but not this index, because {link} is a link: caller counts may lag)"
    refreshing = "(the graph was rebuilt; this index is refreshing, so caller counts may lag)"
    try:
        if time.time() - os.stat(lock).st_mtime < REFRESH_EVERY_S:
            return refreshing
    except OSError:
        pass
    import subprocess

    try:
        with open(lock, "w") as fh:
            fh.write(str(os.getpid()))
        subprocess.Popen(
            [
                sys.executable,  # this one, never a program that a file in the repository names
                "-P",
                "-m",
                "code_intel.agent.grep_index",
                "--db",
                m["db"],
                "--repo",
                m["root"],
                "--out",
                index_path,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            cwd=os.path.dirname(index_path) or ".",
        )
    except OSError:
        return ""
    return refreshing


def annotate(data: dict, index_path: str) -> tuple[str, dict]:
    if data.get("tool_name") != "Grep" or not os.path.exists(index_path):
        return "", {}
    ti = data.get("tool_input") or {}
    tr = data.get("tool_response")
    if isinstance(tr, str):
        tr = {"content": tr}
    tr = tr or {}
    # realpath: on macOS /var is /private/var, and the hook's cwd and CLAUDE_PROJECT_DIR may spell it differently
    cwd = os.path.realpath(data.get("cwd") or os.getcwd())
    root = os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or cwd)
    if root != cwd and not cwd.startswith(root + os.sep):
        root = cwd
    idx = Index(index_path, root)
    behind = maybe_refresh(idx, index_path)
    mode = tr.get("mode") or ti.get("output_mode") or "files_with_matches"
    parts: list[str] = []
    stats: dict = {"mode": mode}
    if mode == "content" and isinstance(tr.get("content"), str):
        hl, st = hit_lines(idx, tr["content"], cwd)
        stats.update(st)
        if hl:
            parts.append("code-intel graph, per hit: the symbol it is in, and what the call on that line resolves to:")
            parts.extend(hl)
    il = ident_lines(idx, ti.get("pattern") or "")
    stats["idents"] = sum(1 for x in il if x.startswith("`"))
    if il:
        parts.append(
            "code-intel graph, definitions named in the pattern and their resolved callers (calls through "
            "self, super() and subclasses included; dynamic calls may be missing):"
        )
        parts.extend(il)
    if not parts:
        return "", stats
    if behind:
        parts.append(behind)
    text = "\n".join(parts)
    if len(text) > MAX_CHARS:
        text = text[: MAX_CHARS - 40].rsplit("\n", 1)[0] + "\n(code-intel annotations truncated)"
    return text, stats


def main(argv: list[str]) -> int:
    t0 = time.perf_counter()
    index_path = ""
    if "--index" in argv:
        index_path = os.path.expandvars(argv[argv.index("--index") + 1])
    text, stats = "", {}
    try:
        data = json.load(sys.stdin)
        text, stats = annotate(data, index_path)
        if text:
            sys.stdout.write(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}}))
    except Exception as e:  # noqa: BLE001 -- a hook must never break the agent's Grep
        stats = {"error": f"{type(e).__name__}: {e}"[:200]}
    log = os.environ.get("CODE_INTEL_HOOK_LOG")
    if log:
        try:
            with open(log, "a") as fh:
                fh.write(json.dumps({"ms": round((time.perf_counter() - t0) * 1000, 2), "chars": len(text), **stats}) + "\n")
        except OSError:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
