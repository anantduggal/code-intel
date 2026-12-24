"""Print code-intel's dead-code verdicts from a built graph as JSON lines (one per symbol node).

Run under the environment of the code-intel version that BUILT the graph (each reads its own format):
    uv run --project <tool checkout> python eval/dead/_ci_extract.py <graph.db>
Versions from before December 2026 stored the graph in Kuzu and are asked in Cypher, so the same script serves every
tool version under test.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from typing import Any

SYMBOL_KINDS = ("Function", "Method", "Class", "Constant")
_SYMBOLS = (
    f"SELECT id, name, kind, file_path, start_line, end_line, metadata FROM CodeNode WHERE kind IN {SYMBOL_KINDS}",
    f"MATCH (n:CodeNode) WHERE n.kind IN {list(SYMBOL_KINDS)} RETURN n.id, n.name, n.kind, n.file_path, n.start_line, n.end_line, n.metadata",
)
_FILES = (
    "SELECT file_path, metadata FROM CodeNode WHERE kind = 'File' AND instr(metadata, 'dead_imports') > 0",
    "MATCH (n:CodeNode) WHERE n.kind = 'File' AND n.metadata CONTAINS 'dead_imports' RETURN n.file_path, n.metadata",
)

Ask = Callable[[tuple[str, str]], list[Any]]


def _open(db_path: str) -> Ask:
    """Ask the graph at *db_path*: a pair of texts, in SQL and in Cypher."""
    import code_intel.db as db

    sql = hasattr(db, "GraphStore")
    graph = db.GraphStore(db_path) if sql else db.KuzuAdapter(db_path)  # type: ignore[attr-defined]  # an older version's
    graph.init_db(read_only=True)
    return lambda texts: list(graph.query(texts[0 if sql else 1]))


def main(db_path: str) -> None:
    """Print one JSON row per symbol, and per import nothing reads, of the graph at *db_path*."""
    ask = _open(db_path)
    for row in [*_symbol_rows(ask), *_import_rows(ask)]:
        print(json.dumps(row))


def _symbol_rows(ask: Ask) -> Iterator[dict[str, Any]]:
    for nid, name, kind, file_path, start, end, meta in ask(_SYMBOLS):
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


def _import_rows(ask: Ask) -> Iterator[dict[str, Any]]:
    """Imports nothing reads, from their File node (``dead_imports``: symbol, line, bound name, evidence); arms older
    than that have none."""
    for file_path, meta in ask(_FILES):
        for symbol, line, bound, evidence in (json.loads(meta) if meta else {}).get("dead_imports") or []:
            row = {"id": f"{file_path}:{bound}@{line}:Import", "name": symbol, "kind": "Import", "file": file_path}
            yield row | {"qualname": bound, "start": line, "end": line, "status": "dead", "detail": "", "reason": evidence}


if __name__ == "__main__":
    main(sys.argv[1])
