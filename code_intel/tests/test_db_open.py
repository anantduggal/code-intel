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
