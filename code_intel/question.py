"""How the graph's file is opened, and a question about it that somebody else wrote, answered in a process of its own.

SQLite looks at a clock between its steps alone, and a single step, or reading the question, can take minutes and gigabytes.
So nothing about such a text is measured or forbidden beforehand. The system can end a process at any moment, whatever it
took is given back, and whoever started it goes on meanwhile. It ends also when nobody waits for it any more.

:meth:`code_intel.db.GraphStore.ask` runs this file. Nothing is imported here but what comes with Python: such a process
starts in about 35 ms, with code_intel.db in about 85.
"""

from __future__ import annotations

import json
import os
import signal
import sqlite3
import sys
import threading
from collections.abc import Sequence
from contextlib import closing
from typing import Any

#: What such a question may do. SQLite asks for each action before it runs anything, and its list of them is closed
#: (sqlite.org/c3ref/c_alter_table.html). All others are refused: writing, ATTACH, PRAGMA, tables of its own.
_READING = frozenset({sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_RECURSIVE})
#: Some readers take these three for the end of a line, and JSON leaves them as they are.
_LINE_ENDS = {code: f"\\u{code:04x}" for code in (0x85, 0x2028, 0x2029)}

sqlite3.register_converter("BOOLEAN", lambda stored: stored != b"0")


def _lower(text: Any) -> str | None:
    try:
        return text.lower()
    except AttributeError:  # as SQLite's own: nothing of nothing, and a number is its text
        return None if text is None else str(text).lower()


def _starts_with(text: Any, start: Any) -> bool | None:
    try:
        return text.startswith(start)
    except (AttributeError, TypeError):
        return None if text is None or start is None else str(text).startswith(str(start))


def _ends_with(text: Any, end: Any) -> bool | None:
    try:
        return text.endswith(end)
    except (AttributeError, TypeError):
        return None if text is None or end is None else str(text).endswith(str(end))


def connect(uri: str) -> sqlite3.Connection:
    """Open the file, with functions of ours: SQLite's own ``lower`` knows the letters A to Z alone, and its LIKE takes
    ``a_b`` for ``axb`` and ``A`` for ``a``."""
    conn = sqlite3.connect(
        uri,
        uri=True,
        isolation_level=None,  # we say where a transaction begins
        detect_types=sqlite3.PARSE_DECLTYPES,
        check_same_thread=False,
    )
    conn.create_function("lower", 1, _lower, deterministic=True)
    conn.create_function("starts_with", 2, _starts_with, deterministic=True)
    conn.create_function("ends_with", 2, _ends_with, deterministic=True)
    return conn


def line(row: Sequence[Any]) -> str:
    """A row as one line of a reply: a JSON list, whatever its values hold."""
    return json.dumps(row, ensure_ascii=False, default=str).translate(_LINE_ENDS)


def answer(uri: str, sql: str, most: int, room: int, memory: int, disk: int) -> dict[str, Any]:
    """The names of the columns, at most *most* rows and *room* bytes of them as lines, and whether there are more; or
    why there is no answer, with SQLite's code for it. SQLite itself refuses to hold more than *memory* bytes. It sorts
    where there is more room: in files that have no name, of *disk* bytes at most, or in memory."""
    try:
        with closing(connect(uri)) as conn:
            for setting in ("trusted_schema = OFF", f"hard_heap_limit = {memory}", f"temp_store = {'FILE' if disk > memory else 'MEMORY'}"):
                conn.execute(f"PRAGMA {setting}")
            conn.set_authorizer(lambda action, *_: sqlite3.SQLITE_OK if action in _READING else sqlite3.SQLITE_DENY)
            rows: list[tuple[Any, ...]] = []
            more = False
            found = conn.execute(sql)
            columns = [name for name, *_ in found.description or ()]
            room -= len(line(columns).encode())
            for row in found:
                if sum(len(value) for value in row if isinstance(value, (str, bytes))) > room:
                    room = -1  # as a line it is longer still, and takes many times its size to write
                else:
                    room -= len(line(row).encode()) + 1
                more = len(rows) == most or room < 0
                if more:
                    break
                rows.append(row)
            return {"columns": columns, "rows": rows, "more": more}
    except MemoryError:
        return {"error": f"it needs more than {memory >> 20} MB of memory", "code": None}
    except (sqlite3.Error, ValueError) as exc:  # ValueError: a text that is no text for SQLite
        return {"error": str(exc), "code": getattr(exc, "sqlite_errorcode", None)}


def _limits(seconds: float, disk: int) -> None:
    """The system ends this process after *seconds*, and refuses it a file of more than *disk* bytes."""
    if os.name == "nt":  # it has neither: a clock of Python's own, for when the server is gone
        clock = threading.Timer(seconds, os._exit, [1])
        clock.daemon = True
        clock.start()
        return
    import resource  # not on Windows

    signal.setitimer(signal.ITIMER_REAL, seconds)
    signal.signal(signal.SIGINT, signal.SIG_DFL)  # who stops the server with Ctrl-C stops this one, too
    resource.setrlimit(resource.RLIMIT_FSIZE, (disk, resource.getrlimit(resource.RLIMIT_FSIZE)[1]))  # nobody may raise the second


def main() -> None:
    asked = json.load(sys.stdin)
    _limits(asked.pop("seconds"), asked["disk"])
    sys.stdout.buffer.write(json.dumps(answer(**asked), default=str).encode())


if __name__ == "__main__":
    main()
