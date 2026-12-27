"""What a change alters is told by looking at what the change touches: in a large project the answer came after the agents had stopped waiting for it."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from code_intel.db import LINKS, GraphStore
from code_intel.pr import breaking
from code_intel.review import flows, removed_uses, start

BEFORE = {
    "shop/__init__.py": "from shop.rates import rate, other\n",
    "shop/rates.py": "def rate(x):\n    return x\n\n\ndef other(x):\n    return x\n\n\ndef price(item):\n    return other(item)\n",
    "shop/bill.py": "from dataclasses import dataclass\n\n\nclass Paper:\n    def size(self):\n        return 1\n\n\n@dataclass\nclass Bill(Paper):\n    a: int\n    b: int = 0\n",
    **{
        f"shop/use{n}.py": f"from shop import other\nfrom shop.bill import Bill\nfrom shop.rates import price, rate\n\n\n"
        f"def use{n}(x):\n    return Bill(rate(x), other(price(x))).size()\n"
        for n in range(4)
    },
}
AFTER = {
    "shop/__init__.py": "\n",
    "shop/rates.py": "def other(x):\n    return x\n\n\ndef price(item, tax):\n    return other(item) * tax\n",
    "shop/bill.py": "from dataclasses import dataclass\n\n\nclass Paper:\n    pass\n\n\n@dataclass\nclass Bill(Paper):\n    a: int\n    b: int\n    c: int\n",
}


@pytest.fixture
def heard(git_repo) -> Callable[..., str]:
    """What the agent hears of the change, in a project that has these files, too."""

    def of(others: dict[str, str], after: dict[str, str] = AFTER) -> str:
        repo = git_repo(f"shop-{len(others)}")
        for path, text in {**BEFORE, **others}.items():
            repo.write(path, text)
        repo.commit("before")
        for path, text in after.items():
            repo.write(path, text)
        repo.commit("after")
        with flows.graphs(repo.path, "HEAD~1", "HEAD") as (report, _):
            assert report.context is not None
            found = start.front(report.context)
            assert not found.failed
            return start.altered(report.context, found)

    return of


def test_what_does_not_touch_the_change_is_not_written_for_the_judge(heard, monkeypatch) -> None:
    rows, leave = list[int](), GraphStore.close

    def closed(store: GraphStore) -> None:
        if store._conn is not None and store.path.parent.name.startswith("code-intel-judge-"):
            rows.append(sum(GraphStore.query(store, f"SELECT count(*) FROM {table}")[0][0] for table in ("CodeNode", "Link")))
        leave(store)

    monkeypatch.setattr(GraphStore, "close", closed)
    alone = heard({})
    beside = heard(
        {f"far{n}.py": "".join(f"def far_{n}_{m}(x):\n    return far_{n}_{(m + 1) % 20}(x)\n\n\n" for m in range(20)) for n in range(10)}
    )
    assert alone == beside and "shop/use3.py" in alone
    assert len(rows) == 2 and rows[0] == rows[1]


def test_each_file_is_read_once_for_all_who_judge_what_is_gone(heard, monkeypatch) -> None:
    tables, read = [0], Counter[tuple[str, str]]()
    modules, parsed = removed_uses._Head._modules_of, removed_uses._parsed

    def made(head: Any, files: set[str]) -> Any:
        tables[0] += 1
        return modules(head, files)

    def one(path: str, source: str, **how: Any) -> Any:
        read[path, source.rstrip("\n")] += 1
        return parsed(path, source, **how)

    monkeypatch.setattr(removed_uses._Head, "_modules_of", made)
    monkeypatch.setattr(removed_uses, "_parsed", one)
    assert "shop/use3.py" in heard({})
    assert tables == [1] and set(read.values()) == {1}


def test_the_project_is_not_searched_for_what_only_the_function_around_it_could_use(heard, monkeypatch) -> None:
    searched, search = list[list[str]](), removed_uses.lines_naming

    def named(folder: Path, head: str | None, names: list[str], *paths: str) -> dict[str, dict[str, dict[int, str]]]:
        searched.append(names)
        return search(folder, head, names, *paths)

    monkeypatch.setattr(removed_uses, "lines_naming", named)
    around = "def around(x):\n    def inner(y):\n        return y\n\n    return inner(x)\n"
    heard({"shop/tools.py": around}, {"shop/tools.py": "def around(x):\n    return x\n"})
    assert searched == []


def test_the_judge_hears_what_the_whole_graph_would_say(heard, monkeypatch, tmp_path) -> None:
    asked, answer = list[str](), breaking._Asked.query

    def both(store: Any, sql: str, parameters: Any = None) -> list[tuple[Any, ...]]:
        if not hasattr(store, "whole"):
            store.whole = GraphStore(tmp_path / "whole.db")
            store.whole.init_db()
            store.whole.bulk_load(store._ix.snap.graph)
        mine = answer(store, sql, parameters)
        assert mine == store.whole.query(sql, parameters), sql
        asked.append(sql)
        return mine

    monkeypatch.setattr(breaking._Asked, "query", both)
    assert "shop/use3.py" in heard({})
    assert len(set(asked)) > 5


OF_SYMBOLS, OF_LINKS = "SELECT id FROM CodeNode WHERE", f"SELECT a.id FROM {LINKS} WHERE"


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT count(*) FROM CodeNode",
        f"SELECT c.id FROM {LINKS} JOIN Link s ON s.source = b.num JOIN CodeNode c ON c.num = s.target WHERE a.id = :x",
        "SELECT b.id FROM CodeNode a JOIN CodeNode b ON b.file_path = a.file_path WHERE a.id = :x",
        "SELECT target FROM Link WHERE type = 'CALLS'",
        f"{OF_SYMBOLS} id = :x OR kind = 'Class'",
        f"{OF_SYMBOLS} id = :x or kind = 'Class'",
        f"{OF_SYMBOLS} NOT name = :x",
        f"{OF_SYMBOLS} NOT kind = 'Class'",
        f"{OF_SYMBOLS} NOT (is_test AND kind = 'Class' AND start_line > 1)",
        f"{OF_SYMBOLS} id = 'shop/rates.py:price:Function'",
        f"{OF_SYMBOLS} name = :x COLLATE NOCASE",
        f"{OF_LINKS} r.type = :x_of AND a.kind = 'Class' OR b.id = :x",
        f"{OF_LINKS} a.file_path = b.file_path",
        f"{OF_LINKS} a.kind = 'Class'",
    ],
)
def test_a_question_that_does_not_say_whose_rows_it_needs_is_refused(tmp_path, sql: str) -> None:
    """Else half a table would answer it, and nobody would see that."""
    with pytest.raises(ValueError, match="nobody knows which rows"):
        breaking._Asked(tmp_path / "graph.db", None).query(sql, {"x": "x"})  # type: ignore[arg-type]
