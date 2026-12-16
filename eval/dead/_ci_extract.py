"""Print code-intel's dead-code verdicts from a built graph as JSON lines (one per symbol node).

Run under the environment of the code-intel version that BUILT the graph (its Kuzu reads its own format):
    uv run --project <tool checkout> python eval/dead/_ci_extract.py <graph.db>
It reads only kuzu, so the same script serves every tool version under test.
"""

from __future__ import annotations

import json
import sys

import kuzu

SYMBOL_KINDS = ("Function", "Method", "Class", "Constant")


def main(db_path: str) -> None:
    try:
        db = kuzu.Database(db_path, read_only=True)
    except TypeError:  # very old kuzu signatures
        db = kuzu.Database(db_path)
    conn = kuzu.Connection(db)
    res = conn.execute(
        "MATCH (n:CodeNode) WHERE n.kind IN $kinds RETURN n.id, n.name, n.kind, n.file_path, n.start_line, n.end_line, n.metadata",
        {"kinds": list(SYMBOL_KINDS)},
    )
    assert not isinstance(res, list)  # one statement, one result
    while res.has_next():
        nid, name, kind, file_path, start, end, meta = res.get_next()
        m = json.loads(meta) if meta else {}
        qual = nid.rsplit(":", 2)[1] if nid.count(":") >= 2 else name
        print(
            json.dumps(
                {
                    "id": nid,
                    "name": name,
                    "kind": kind,
                    "file": file_path,
                    "qualname": qual,
                    "start": start,
                    "end": end,
                    "status": m.get("dead_status", ""),
                    "detail": m.get("dead_detail", ""),
                    "reason": m.get("dead_reason") or m.get("alive_reason", ""),
                }
            )
        )


if __name__ == "__main__":
    main(sys.argv[1])
