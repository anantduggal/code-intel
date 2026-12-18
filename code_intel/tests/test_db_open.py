"""Every Kuzu database is opened with a bounded address-space reservation, so a process can hold many."""

from __future__ import annotations

import pytest

from code_intel.db import DEFAULT_MAX_DB_SIZE, MAX_DB_SIZE_ENV, KuzuAdapter, max_db_size


def test_many_databases_can_be_open_at_once(tmp_path):
    # Kuzu's default reservation (8 TB) fails at about the 15th open database in one process
    adapters = []
    try:
        for i in range(40):
            a = KuzuAdapter(tmp_path / f"g{i}.db")
            a.init_db()
            adapters.append(a)
        assert adapters[-1].query("MATCH (n:CodeNode) RETURN count(n)") == [[0]]
    finally:
        for a in adapters:
            a.close()


def test_close_is_idempotent_and_reopenable(tmp_path):
    with KuzuAdapter(tmp_path / "g.db") as a:
        a.init_db()
    a.close()
    a.init_db(read_only=True)
    assert a.query("MATCH (n:CodeNode) RETURN count(n)") == [[0]]
    a.close()


@pytest.mark.parametrize(("raw", "expected"), [
    ("", DEFAULT_MAX_DB_SIZE), (str(1 << 40), 1 << 40), ("1000000000", DEFAULT_MAX_DB_SIZE),
    ("-4", DEFAULT_MAX_DB_SIZE), ("lots", DEFAULT_MAX_DB_SIZE),
])
def test_max_db_size_from_env(monkeypatch, raw, expected):
    monkeypatch.setenv(MAX_DB_SIZE_ENV, raw)
    assert max_db_size() == expected


def test_a_readers_pool_tracks_the_existing_graph_size(tmp_path):
    from code_intel.db import _buffer_pool_size

    path = tmp_path / "graph.db"
    assert _buffer_pool_size(path, read_only=True) == 0
    with path.open("wb") as db:
        assert _buffer_pool_size(path, read_only=True) == 0
        db.truncate(83 << 20)
        assert _buffer_pool_size(path, read_only=True) == 512 << 20
        db.truncate(160 << 20)
        assert _buffer_pool_size(path, read_only=True) == 640 << 20
        db.truncate((1 << 30) + 1)
        assert _buffer_pool_size(path, read_only=True) == 0


def test_a_writer_of_a_small_graph_opens_with_native_sizing_and_a_reader_with_the_bound(tmp_path, monkeypatch):
    """A writer may reload whole tables or bulk-load the graph again: a bounded pool ran out on VS Code's builds."""
    import code_intel.db as db

    path = tmp_path / "graph.db"
    with path.open("wb") as f:
        f.truncate(83 << 20)
    pools: list[int] = []
    monkeypatch.setattr(db.kuzu, "Database", lambda *args, **kwargs: pools.append(kwargs["buffer_pool_size"]))

    db.open_database(path, read_only=True)
    db.open_database(path)

    assert pools == [512 << 20, 0]  # 0 is Kuzu's native sizing


def test_copy_workers_are_bounded_without_limiting_readers(tmp_path, monkeypatch):
    import code_intel.db as db

    threads = []
    monkeypatch.setattr(db.kuzu, "Database", lambda *args, **kwargs: threads.append(kwargs["max_num_threads"]))
    path = tmp_path / "graph.db"
    monkeypatch.setattr(db.os, "cpu_count", lambda: 64)
    db.open_database(path)
    db.open_database(path, read_only=True)
    monkeypatch.setattr(db.os, "cpu_count", lambda: 1)
    db.open_database(path)
    assert threads == [2, 0, 1]
