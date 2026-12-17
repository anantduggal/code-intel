"""Print code-intel's dead-code verdicts from a built graph as JSON lines (one per symbol node).

Run under the environment of the code-intel version that BUILT the graph (its Kuzu reads its own format):
    uv run --project <tool checkout> python eval/dead/_ci_extract.py <graph.db>
It reads only kuzu, so the same script serves every tool version under test.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Iterator
from typing import Any

import kuzu

SYMBOL_KINDS = ("Function", "Method", "Class", "Constant")


# The read-only cap code_intel.db.open_database applies: an uncapped kuzu.Database reserves 8 TB of address space,
# which slows every later fork in the process (code_intel/tests/test_kuzu_open_guard.py).
_MAX_DB_SIZE = 1 << 36  # code_intel.db.DEFAULT_MAX_DB_SIZE


def _open_raw(db_path: str) -> kuzu.Database:
    """A capped open for arms older than ``code_intel.db.open_database`` (this script runs under every arm)."""
    try:
        return kuzu.Database(db_path, read_only=True, max_db_size=_MAX_DB_SIZE)
    except TypeError:  # kuzu versions without max_db_size / read_only
        return kuzu.Database(db_path)


def _open(db_path: str) -> kuzu.Database:
    try:
        from code_intel.db import open_database
    except ImportError:
        return _open_raw(db_path)
    return open_database(db_path, read_only=True)


def _resolve(db_path: str) -> str:
    """The database a ``--db`` path names. A build with graph revisions publishes it as
    ``<state>/graphs/<CURRENT>/graph.db``; an arm from before them has no resolver and writes it where the path says."""
    try:
        from code_intel.freshness.revisions import resolve_graph
    except ImportError:
        return db_path
    return str(resolve_graph(db_path))


def main(db_path: str) -> None:
    """Print one JSON row per symbol, per import nothing reads and per unused nested function or private constant,
    of the graph at *db_path*."""
    conn = kuzu.Connection(_open(_resolve(db_path)))
    for row in [*_symbol_rows(conn), *_import_rows(conn), *_local_rows(conn)]:
        print(json.dumps(row))


def _symbol_rows(conn: kuzu.Connection) -> Iterator[dict[str, Any]]:
    res = conn.execute(
        "MATCH (n:CodeNode) WHERE n.kind IN $kinds RETURN n.id, n.name, n.kind, n.file_path, n.start_line, n.end_line, n.metadata",
        {"kinds": list(SYMBOL_KINDS)},
    )
    assert not isinstance(res, list)  # one statement, one result
    while res.has_next():
        nid, name, kind, file_path, start, end, meta = res.get_next()
        m = json.loads(meta) if meta else {}
        yield {
            "id": nid,
            "name": name,
            "kind": kind,
            "file": file_path,
            "qualname": nid.rsplit(":", 2)[1] if nid.count(":") >= 2 else name,
            "start": start,
            "end": end,
            "status": m.get("dead_status", ""),
            "detail": m.get("dead_detail", ""),
            "reason": m.get("dead_reason") or m.get("alive_reason", ""),
            "evidence": m.get("dead_evidence", ""),
        }


def _import_rows(conn: kuzu.Connection) -> Iterator[dict[str, Any]]:
    """Imports nothing reads, from their File node (``dead_imports``: symbol, line, bound name, evidence); arms older
    than that have none."""
    res = conn.execute("MATCH (n:CodeNode) WHERE n.kind = 'File' AND n.metadata CONTAINS 'dead_imports' RETURN n.file_path, n.metadata")
    assert not isinstance(res, list)
    while res.has_next():
        file_path, meta = res.get_next()
        for symbol, line, bound, evidence in (json.loads(meta) if meta else {}).get("dead_imports") or []:
            row = {"id": f"{file_path}:{bound}@{line}:Import", "name": symbol, "kind": "Import", "file": file_path}
            yield row | {"qualname": bound, "start": line, "end": line, "status": "dead", "detail": "", "reason": evidence}


def _local_rows(conn: kuzu.Connection) -> Iterator[dict[str, Any]]:
    """Nested functions and private constants nothing reads, from their File node (``dead_locals``: kind, qualname,
    line, end line, evidence); arms older than that have none."""
    res = conn.execute("MATCH (n:CodeNode) WHERE n.kind = 'File' AND n.metadata CONTAINS 'dead_locals' RETURN n.file_path, n.metadata")
    assert not isinstance(res, list)
    while res.has_next():
        file_path, meta = res.get_next()
        for kind, qualname, line, end, evidence in (json.loads(meta) if meta else {}).get("dead_locals") or []:
            node_kind = "Constant" if kind == "constant" else "Function"
            row = {"id": f"{file_path}:{qualname}:{node_kind}", "name": qualname.rsplit(".", 1)[-1], "kind": node_kind}
            yield row | {
                "file": file_path,
                "qualname": qualname,
                "start": line,
                "end": end,
                "status": "dead",
                "detail": "",
                "reason": evidence,
                "evidence": evidence,
            }


if __name__ == "__main__":
    main(sys.argv[1])
