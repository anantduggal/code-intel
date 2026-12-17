"""Build the grep-hook sidecar index: a small SQLite file derived from a built graph.

The Grep hook (``code_intel/agent/grep_hook.py``) runs once per Grep call, so it must start in milliseconds. It cannot
import code_intel or open the Kuzu graph. Instead it reads this index: definitions with their line spans, every
resolved CALLS edge with its call-site line, and the size, mtime and sha1 of each indexed file. The hook uses those
to annotate only hits in files whose content still matches the graph.

Built by ``code-intel setup --grep-hook``. When the graph is rebuilt, the hook notices on its next call (the graph
stamp changed) and starts this module in the background to refresh the index.

    python -P -m code_intel.agent.grep_index --db .code-intel/graph.db --repo . [--out <index>]
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

from code_intel.freshness.revisions import graph_dir

FORMAT = "1"
INDEX_NAME = "grep_hook.sqlite"
DEF_KINDS = {"Function", "Method", "Class", "Interface", "Enum", "TypeAlias"}

SCHEMA = """
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE files (path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, sha1 TEXT);
CREATE TABLE defs (path TEXT, start INTEGER, end INTEGER, qual TEXT, kind TEXT, sid TEXT);
CREATE TABLE calls (path TEXT, line INTEGER, caller TEXT, caller_qual TEXT, callee TEXT, callee_path TEXT,
                    callee_qual TEXT);
CREATE TABLE names (name TEXT, sid TEXT, path TEXT, start INTEGER, kind TEXT, n_callers INTEGER);
"""
INDEXES = """
CREATE INDEX defs_path ON defs (path, start);
CREATE INDEX calls_at ON calls (path, line);
CREATE INDEX calls_callee ON calls (callee);
CREATE INDEX names_name ON names (name);
"""


def default_index(db: Path) -> Path:
    return Path(db).parent / INDEX_NAME


def graph_pickle(db: Path) -> Path:
    """The graph's pickle for a ``--db`` argument: in ``graphs/<CURRENT rev>/`` once builds publish revisions
    (grep_hook.graph_pickle finds the same file without importing code_intel)."""
    return graph_dir(db) / "graph.pickle"


def graph_stamp(db: Path) -> str:
    """Changes whenever the graph is rebuilt (every build writes a new pickle, in a new revision)."""
    st = graph_pickle(db).stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def _qual(sid: str, path: str) -> str:
    head = sid.rsplit(":", 1)[0]
    return head[len(path) + 1 :] if head.startswith(path + ":") else head


def build_index(db: Path, repo: Path, out: Path | None = None, python: str | None = None) -> dict:
    """Write the index for the graph at ``db`` (its published revision's ``graph.pickle``) and the checkout at
    ``repo``."""
    from code_intel.graph_diff import load_graph

    t0 = time.perf_counter()
    db, repo = Path(db).resolve(), Path(repo).resolve()
    out = Path(out) if out else default_index(db)
    pickle_path = graph_pickle(db)
    if not pickle_path.exists():
        raise FileNotFoundError(f"no graph.pickle for {db} in {pickle_path.parent}: build the graph first (code-intel build)")
    stamp = graph_stamp(db)
    graph = load_graph(pickle_path)
    nodes = {n.id: n for n in graph.iter_nodes()}

    defs, files = [], set()
    for n in nodes.values():
        kind = str(getattr(n.kind, "value", n.kind))
        if kind == "File":
            files.add(n.file_path)
        elif kind in DEF_KINDS and n.start_line:
            defs.append((n.file_path, int(n.start_line), int(n.end_line or n.start_line), _qual(n.id, n.file_path), kind, n.id))
    calls, n_callers = [], {}
    seen = set()
    for e in graph.iter_edges():
        if str(getattr(e.type, "value", e.type)) != "CALLS":
            continue
        src, dst = nodes.get(e.source_id), nodes.get(e.target_id)
        if src is None or dst is None or str(getattr(dst.kind, "value", dst.kind)) not in DEF_KINDS:
            continue  # calls into external modules name no repo symbol
        line = (e.metadata or {}).get("call_line") or (e.metadata or {}).get("source_line")
        if not line:
            continue
        key = (src.file_path, int(line), e.source_id, e.target_id)
        if key in seen:
            continue
        seen.add(key)
        src_kind = str(getattr(src.kind, "value", src.kind))
        calls.append(
            (
                *key[:3],
                _qual(src.id, src.file_path) if src_kind in DEF_KINDS else "<module>",
                e.target_id,
                dst.file_path,
                _qual(dst.id, dst.file_path),
            )
        )
        n_callers.setdefault(e.target_id, set()).add(e.source_id)

    file_rows = []
    for rel in sorted(files):
        p = repo / rel
        try:
            st = p.stat()
            sha = hashlib.sha1(p.read_bytes()).hexdigest()
        except OSError:
            continue
        file_rows.append((rel, st.st_size, st.st_mtime_ns, sha))

    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{out.name}.", dir=out.parent)
    os.close(fd)
    try:
        con = sqlite3.connect(tmp)
        con.executescript(SCHEMA)
        con.executemany("INSERT INTO files VALUES (?,?,?,?)", file_rows)
        con.executemany("INSERT INTO defs VALUES (?,?,?,?,?,?)", defs)
        con.executemany("INSERT INTO calls VALUES (?,?,?,?,?,?,?)", calls)
        con.executemany(
            "INSERT INTO names VALUES (?,?,?,?,?,?)",
            [(q.rsplit(".", 1)[-1], sid, path, start, kind, len(n_callers.get(sid, ()))) for path, start, _end, q, kind, sid in defs],
        )
        con.executescript(INDEXES)
        meta = {
            "format": FORMAT,
            "root": str(repo),
            "db": str(db),
            "graph_stamp": stamp,
            "python": python or sys.executable,
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "n_files": str(len(file_rows)),
            "n_defs": str(len(defs)),
            "n_calls": str(len(calls)),
        }
        con.executemany("INSERT INTO meta VALUES (?,?)", meta.items())
        con.commit()
        con.close()
        os.chmod(tmp, 0o644)
        os.replace(tmp, out)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return {
        "index": str(out),
        "files": len(file_rows),
        "defs": len(defs),
        "calls": len(calls),
        "build_s": round(time.perf_counter() - t0, 2),
        "bytes": out.stat().st_size,
    }


def index_is_fresh(index: Path, db: Path) -> bool:
    try:
        con = sqlite3.connect(f"file:{index}?mode=ro", uri=True)
        try:
            meta = dict(con.execute("SELECT k, v FROM meta"))
        finally:
            con.close()
        return meta.get("format") == FORMAT and meta.get("graph_stamp") == graph_stamp(db)
    except (sqlite3.Error, OSError):
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--repo", default=".")
    ap.add_argument("--out", default=None)
    ap.add_argument("--python", default=None, help="interpreter the hook uses to start a refresh (default: this one)")
    a = ap.parse_args(argv)
    lock = Path(a.out or default_index(Path(a.db))).with_suffix(".refreshing")
    try:
        info = build_index(Path(a.db), Path(a.repo), Path(a.out) if a.out else None, a.python)
    finally:
        lock.unlink(missing_ok=True)
    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
