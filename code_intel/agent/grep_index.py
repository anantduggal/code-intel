"""Build the grep-hook sidecar index: a small SQLite file derived from a built graph.

The Grep hook (``code_intel/agent/grep_hook.py``) runs once per Grep call, so it must start in milliseconds. It cannot
import code_intel or open the graph. Instead it reads this index: definitions with their line spans, every
resolved CALLS edge with its call-site line, and what the graph's build read of each file: size, mtime and digest.

Built by ``code-intel setup --grep-hook``. The hook compares it with the files at each call. Where they differ it has this module
bring the graph up to date (:mod:`code_intel.freshness.ask`) and the index with it, and waits.

    python -P -m code_intel.agent.grep_index --db .code-intel/graph.db --repo . [--out <index>]
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import tempfile
import time
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path

from code_intel.agent.grep_hook import MISSING, SCHEMA, files_of, hold, names_digest, with_endings
from code_intel.freshness.ask import up_to_date
from code_intel.freshness.current import waited_for, waits_for
from code_intel.freshness.revisions import DATABASE, LinkedState, graph_dir, refuse_links, state_of
from code_intel.git_settings import for_reading
from code_intel.graph import places_at
from code_intel.mcp.formatting import doubtful_lines
from pipeline.file_state import FileState, as_read, file_state
from pipeline.fingerprint import BuildManifest, resolve_repo_root

INDEX_NAME = "grep_hook.sqlite"
DEF_KINDS = {"Function", "Method", "Class", "Interface", "Enum", "TypeAlias"}

INDEXES = """
CREATE INDEX defs_path ON defs (path, start);
CREATE INDEX calls_at ON calls (path, line);
CREATE INDEX calls_callee ON calls (callee);
CREATE INDEX names_name ON names (name);
"""


def default_index(db: Path) -> Path:
    return state_of(db) / INDEX_NAME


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


def _as_the_graph_read(rel: str, repo: Path, read: Mapping[str, FileState]) -> tuple[int, int, str]:
    """Size, mtime and digest of a file as the build read it, not as it is now; as it is now for a graph that does not say."""
    state = read.get(rel) or file_state(repo / rel)
    assert state is not None
    return state.size, state.mtime_ns, as_read(state).sha256


def build_index(db: Path, repo: Path, out: Path | None = None) -> dict:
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
    manifest = BuildManifest.load(pickle_path.parent)
    read = (manifest.read_files or {}) if manifest is not None else {}
    calls, n_callers = [], {}
    for e in graph.iter_edges():
        if str(getattr(e.type, "value", e.type)) != "CALLS":
            continue
        src, dst = nodes.get(e.source_id), nodes.get(e.target_id)
        if src is None or dst is None or str(getattr(dst.kind, "value", dst.kind)) not in DEF_KINDS:
            continue  # calls into external modules name no repo symbol
        src_kind = str(getattr(src.kind, "value", src.kind))
        lines = doubtful_lines(places_at(e.confidence, e.metadata))
        for line, uncertain in lines.items():
            calls.append(
                (
                    src.file_path,
                    line,
                    e.source_id,
                    _qual(src.id, src.file_path) if src_kind in DEF_KINDS else "<module>",
                    e.target_id,
                    dst.file_path,
                    _qual(dst.id, dst.file_path),
                    uncertain,
                )
            )
        if lines:
            n_callers.setdefault(e.target_id, set()).add(e.source_id)

    # a path of another repository in the graph (--frontend, [[repos]]) need not be one under this folder
    here = manifest is not None and not manifest.frontend_root and not manifest.commits
    file_rows = [(rel, *_as_the_graph_read(rel, repo, read)) for rel in sorted(files) if (repo / rel).is_file() or (here and rel in read)]

    waits = waited_for(manifest) if manifest is not None else None
    names = with_endings(files_of(str(repo)), endings := None if waits is None else sorted(waits))
    known = {rel for rel, *_ in file_rows}
    file_rows += [(name, 0, 0, MISSING) for name in names if name not in known and not (repo / name).exists()]

    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{out.name}.", dir=out.parent)
    os.close(fd)
    try:
        con = sqlite3.connect(tmp)
        con.executescript(SCHEMA)
        written = {rel: state.language for rel, state in read.items()}
        waited = {
            rel: manifest is None or waits is None or waits_for(rel, written.get(rel, ""), waits, manifest.looked_for)
            for rel, *_ in file_rows
        }
        con.executemany("INSERT INTO files VALUES (?,?,?,?,?)", [(*row, waited[row[0]]) for row in file_rows])
        con.executemany("INSERT INTO defs VALUES (?,?,?,?,?,?)", defs)
        con.executemany("INSERT INTO calls VALUES (?,?,?,?,?,?,?,?)", calls)
        con.executemany(
            "INSERT INTO names VALUES (?,?,?,?,?,?)",
            [(q.rsplit(".", 1)[-1], sid, path, start, kind, len(n_callers.get(sid, ()))) for path, start, _end, q, kind, sid in defs],
        )
        con.executescript(INDEXES)
        meta = {
            "format": SCHEMA,
            "db": os.path.relpath(state_of(db) / DATABASE, out.parent.resolve()),  # where grep_hook.graph_pickle looks
            "graph_stamp": stamp,
            "names": names_digest(names),
            "waits": json.dumps(endings),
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
        return meta.get("format") == SCHEMA and meta.get("graph_stamp") == graph_stamp(db)
    except (sqlite3.Error, OSError):
        return False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", required=True)
    ap.add_argument("--repo", default=None, help="default: the project that the graph is of")
    ap.add_argument("--out", default=None)
    a = ap.parse_args(argv)
    lock = Path(a.out or default_index(Path(a.db))).with_suffix(".refreshing")
    try:
        refuse_links(lock.parent)
    except LinkedState as exc:
        ap.error(str(exc))
    if os.name == "nt" and hold(str(lock)) is None:  # elsewhere the hook gives it to this process, which has it to its end
        return 0
    try:
        with for_reading():
            folder = up_to_date(Path(a.db)).parent
        manifest = BuildManifest.load(folder)
        if (manifest is None or manifest.read_files is None) and lock.with_suffix(Path(a.out or INDEX_NAME).suffix).exists():
            ap.error(f"the graph in {folder} does not say which files it was built from, and nothing here can build it again")
        info = build_index(Path(a.db), resolve_repo_root(Path(a.db), a.repo), Path(a.out) if a.out else None)
    except BaseException as exc:
        with suppress(OSError):  # for the Greps that wait: another update would end the same way
            lock.write_text(f"{type(exc).__name__}: {exc}")
        raise
    print(json.dumps(info))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
