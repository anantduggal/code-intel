"""File syntax records across incremental graph publications."""

from pathlib import Path

from code_intel.db import GraphStore
from code_intel.graph import KnowledgeGraph
from pipeline.file_records import FileRecords


def test_one_edit_writes_one_record_and_deleted_paths_disappear(tmp_path: Path) -> None:
    graph = KnowledgeGraph()
    graph.kept["go"] = {"keep": True}
    for language in ("c", "java"):
        rows = FileRecords(graph, None, language, "1")
        for path in ("b:1", "a"):
            rows.put(path, rows.key(path, b"text", False), b"" if path == "a" else b"\x00\xff")
    db = tmp_path / "test.db"
    with GraphStore(db) as store:
        store.init_db()
        store.bulk_load(graph)
    with GraphStore(db) as store:
        store.init_db()
        old = store.read()
        assert old.kept == graph.kept
        new = KnowledgeGraph(kept=dict(old.kept))
        rows = FileRecords(new, old, "c", "1")
        assert rows.get("a", rows.key("a", b"text", False)) == b""
        assert rows.get("b:1", rows.key("b:1", b"edit", False)) is None
        rows.put("b:1", rows.key("b:1", b"edit", False), b"edited")
        assert store._conn is not None
        start = store._conn.total_changes
        store.update(new)
        assert store._conn.total_changes == start + 1
        after = store.read()
        assert after.kept == new.kept
        left = KnowledgeGraph(kept=dict(after.kept))
        FileRecords(left, after, "c", "2")
        store.update(left)
        assert store.read().kept == {"java": graph.kept["java"], "go": {"keep": True}}


def test_record_key_and_integrity() -> None:
    saved = KnowledgeGraph()
    write = FileRecords(saved, None, "c", "1")
    key = write.key("p", b"ab", "c", False)
    write.put("p", key, b"payload")
    for version, args in [("2", (b"ab", "c", False)), ("1", (b"a", "bc", False)), ("1", (b"ab", "c", 0))]:
        read = FileRecords(KnowledgeGraph(), saved, "c", version)
        assert read.get("p", read.key("p", *args)) is None
    saved.kept["c"]["syntax"]["p"] = saved.kept["c"]["syntax"]["p"][:-1]
    assert FileRecords(KnowledgeGraph(), saved, "c", "1").get("p", key) is None
