"""The stored code graph: one SQLite file with a row for each symbol and a row for each link.

A symbol has a number of its own, ``num``, and a link holds two numbers: ids are long, and a graph has several links for
each symbol. A build writes the file in its private staging folder and publishes the folder whole
(:mod:`code_intel.freshness.revisions`). A published file is never changed, so readers need no lock and may lie in a
folder that nobody can write to.

The code asks in SQL, with these names: ``a`` is where a link starts, ``r`` the link and ``b`` where it leads (:data:`LINKS`).
Only what comes with Python is used, and no feature newer than SQLite 3.9 (2015).
"""

from __future__ import annotations

import gc
import io
import json
import logging
import os
import pickle
import resource
import sqlite3
import subprocess
import sys
import tempfile
import threading
import zlib
from collections.abc import Callable, Hashable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, TypeVar

import click

from code_intel import question
from code_intel.constants import GIVES_OUT, EdgeType, NodeKind
from code_intel.freshness.delta import RowChanges
from code_intel.freshness.revisions import resolve_graph
from code_intel.graph import GraphReader, KnowledgeGraph, one_for_each_pair
from code_intel.models import Edge, Node

if TYPE_CHECKING:
    import pyarrow

logger = logging.getLogger(__name__)

_COLUMNS = {
    "id": "TEXT NOT NULL",
    "name": "TEXT",
    "kind": "TEXT",
    "file_path": "TEXT",
    "start_line": "INTEGER",
    "end_line": "INTEGER",
    "docstring": "TEXT",
    "size_bytes": "INTEGER",
    "line_count": "INTEGER",
    "qualified_name": "TEXT",
    "decorators": "TEXT",
    "parameters": "TEXT",
    "is_async": "BOOLEAN",
    "is_test": "BOOLEAN",
    "source": "TEXT",
    "repo": "TEXT",
    "metadata": "TEXT",
}
#: Every column of a symbol, in the order :meth:`GraphStore.find_node` gives them.
SYMBOL_COLUMNS = ", ".join(_COLUMNS)

T = TypeVar("T")

_TABLES = (
    f"CREATE TABLE CodeNode (num INTEGER PRIMARY KEY, {', '.join(f'{name} {kind}' for name, kind in _COLUMNS.items())})",
    "CREATE TABLE Link (source INTEGER NOT NULL REFERENCES CodeNode(num), target INTEGER NOT NULL REFERENCES CodeNode(num), "
    "type TEXT NOT NULL, confidence REAL, metadata TEXT, PRIMARY KEY (source, target, type)) WITHOUT ROWID",
    "CREATE VIEW CodeRelation AS SELECT s.id AS source_id, t.id AS target_id, l.type AS type, l.confidence AS confidence, "
    "l.metadata AS metadata FROM Link l JOIN CodeNode s ON s.num = l.source JOIN CodeNode t ON t.num = l.target",
    # Which files hold a word (:mod:`code_intel.skills.words`): no symbol and no link hangs on it.
    "CREATE TABLE FileWords (path TEXT PRIMARY KEY, cut TEXT NOT NULL, stamp TEXT, words BLOB) WITHOUT ROWID",
    "CREATE TABLE Kept (name TEXT PRIMARY KEY, value TEXT NOT NULL)",  # what the next update needs beside the graph
)
#: The files of Rust with a module that gives a name out, for ``WHERE``: written like this it is found in an index of these files alone.
GIVES_NAMES_OUT = f"kind = '{NodeKind.FILE}' AND instr(metadata, '\"{GIVES_OUT}\"') > 0"
#: Made after the rows are in, which is faster than keeping them up to date row by row.
_INDEXES = (
    "CREATE UNIQUE INDEX symbol_id ON CodeNode (id)",
    "CREATE INDEX symbols_in_file ON CodeNode (file_path)",
    "CREATE INDEX symbols_of_a_name ON CodeNode (name)",
    "CREATE INDEX symbols_of_a_name_in_any_letters ON CodeNode (name COLLATE NOCASE)",
    f"CREATE INDEX files_that_give_names_out ON CodeNode (kind) WHERE {GIVES_NAMES_OUT}",
    "CREATE INDEX links_into ON Link (target, type)",
)

#: Stored links ``r`` with symbols ``a`` and ``b`` at their ends, including evidence of direct recursion.
LINKS = "Link r JOIN CodeNode a ON a.num = r.source JOIN CodeNode b ON b.num = r.target"
DEPENDENCY_LINKS = f"{LINKS} AND NOT (r.source = r.target AND r.type = 'CALLS')"

_INSERT_NODE = f"INSERT INTO CodeNode VALUES ({', '.join('?' * (len(_COLUMNS) + 1))})"
_UPDATE_NODE = f"UPDATE CodeNode SET {', '.join(f'{name} = ?' for name in _COLUMNS)} WHERE num = ?"
_INSERT_LINK = "INSERT INTO Link VALUES (?, ?, ?, ?, ?)"
_DELETE_LINK = "DELETE FROM Link WHERE source = ? AND target = ? AND type = ?"
_KEEP = "INSERT OR REPLACE INTO Kept VALUES (?, ?)"
_KEEP_CHANGED = "INSERT INTO Kept VALUES (?, ?) ON CONFLICT(name) DO UPDATE SET value = excluded.value WHERE Kept.value != excluded.value"
_SYNTAX_FILE = "syntax:"
_RUST_HEADER = "rust:0"
_RUST_FILE = "rust:file:"
_RUST_FILE_FIELDS = ("records", "reads", "uses", "unplaced")
_DAMAGED_RUST = (
    pickle.UnpicklingError,
    EOFError,
    ArithmeticError,
    AttributeError,
    ImportError,
    LookupError,
    TypeError,
    ValueError,
    zlib.error,
)
_BLOCK = 256

_KINDS = {kind.value: kind for kind in NodeKind}
_TYPES = {kind.value: kind for kind in EdgeType}

#: A question that somebody else wrote may never end, or want more memory and disk than there is.
LONGEST_QUESTION_S = 10.0
LARGEST_REPLY = 1 << 20
MOST_MEMORY = 1 << 28
LARGEST_SORT = 1 << 30
#: What SQLite says of a file that is damaged.
_DAMAGED = frozenset({sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB})


class UnreadableDatabase(click.ClickException):
    """The file is no graph that this version can read. It ends any command with this sentence, not with a traceback."""

    def __init__(self, path: Path) -> None:
        if path.is_dir():
            super().__init__(f"{path} is a folder. --db names the file of a graph, such as {path / 'graph.db'}.")
        elif path.exists() and not os.access(path, os.R_OK):
            super().__init__(f"This user may not read {path}.")
        else:
            super().__init__(f"{path} holds no graph that this version of code-intel can read. Run `code-intel build` to build it again.")


class BadQuestion(ValueError):
    """A question to :meth:`GraphStore.ask` without an answer. ``refused``: it would do more than read the graph."""

    def __init__(self, reason: str, *, refused: bool = False) -> None:
        super().__init__(reason)
        self.refused = refused


def _room_to_sort() -> tuple[dict[str, str], int]:
    """The folder for the files that a question sorts in, as SQLite reads it, and how large the system lets one be:
    0 where nothing can be written, in a sandbox for example."""
    try:
        folder = {"SQLITE_TMPDIR": tempfile.gettempdir()}
    except FileNotFoundError:
        return {}, 0
    allowed, _ = resource.getrlimit(resource.RLIMIT_FSIZE)  # `ulimit -f`
    return folder, LARGEST_SORT if allowed == resource.RLIM_INFINITY else min(allowed, LARGEST_SORT)


def among(parameter: str) -> str:
    """``IN`` the list that is given as ``:parameter``, however long it is (SQLite takes no list, but it reads JSON)."""
    return f"IN (SELECT value FROM json_each(:{parameter}))"


def in_any_letters(parameter: str, name: str) -> str:
    """The condition for the symbols of the *name* that is given as ``:parameter`` in small letters, however they write it. SQLite finds those
    of A to Z in an index. It knows no other small letters, and an index may not call a function of ours, so other names are all compared."""
    return f"name = :{parameter} COLLATE NOCASE" if name.isascii() else f"lower(name) = :{parameter}"


def by_place(symbol: str = "") -> str:
    """For ``ORDER BY``: a symbol's path, known lines before unknown, line, id."""
    at = f"{symbol}." if symbol else ""
    return f"{at}file_path, {at}start_line IS NULL, {at}start_line, {at}id"


def surest_first(symbol: str) -> str:
    """For ``ORDER BY``: the links ``r`` without a confidence, then from the highest down; ties by the *symbol*'s place."""
    return f"r.confidence IS NOT NULL, r.confidence DESC, {by_place(symbol)}"


def _derive_repo(node_id: str, kind_value: str, metadata_json: str | None) -> str:
    """Derive the repo classification for a node.

    Rules:
    - metadata.repo when set: the repository name in a [[repos]] build ("shared" for a node two repositories
      have); in a legacy build "fe"/"be", as before
    - frontend/ prefix -> "fe"
    - Everything else -> "be"
    """
    if metadata_json is not None and '"repo"' in metadata_json:  # parse only the few nodes that may carry one
        repo = json.loads(metadata_json).get("repo")
        if repo:
            return repo
    if node_id.startswith("frontend/"):
        return "fe"
    return "be"


def kept_edges(edges: Iterable[Edge], node_ids: set[str]) -> dict[tuple[str, str, EdgeType], Edge]:
    """The edges that are stored, by source, target and type: both ends are there, and one for each (``one_for_each_pair``)."""
    best, dangling, _ = one_for_each_pair(edges, node_ids)
    if dangling:
        logger.warning("Filtered %d dangling edges (unresolved/external targets)", dangling)
    return best


def _plain(node: Node) -> tuple[Any, ...]:
    """The columns of a symbol that hold no JSON, in the order of the table."""
    return (
        node.id, node.name, node.kind.value, node.file_path, node.start_line, node.end_line, node.docstring, node.size_bytes,
        node.line_count, node.qualified_name, node.parameters, node.is_async, node.is_test, node.source,
    )  # fmt: skip


def _node_row(node: Node) -> tuple[Any, ...]:
    metadata = json.dumps(node.metadata) if node.metadata is not None else None
    decorators = json.dumps(node.decorators) if node.decorators is not None else None
    return (
        node.id, node.name, node.kind.value, node.file_path, node.start_line, node.end_line, node.docstring, node.size_bytes,
        node.line_count, node.qualified_name, decorators, node.parameters, node.is_async, node.is_test, node.source,
        _derive_repo(node.id, node.kind.value, metadata), metadata,
    )  # fmt: skip


def _link_rows(edges: Iterable[Edge], number: Mapping[str, int]) -> list[tuple[Any, ...]]:
    """In the order of the table's key, which is how SQLite writes them fastest."""
    rows = [(number[e.source_id], number[e.target_id], e.type.value, e.confidence, json.dumps(e.metadata)) for e in edges]
    return sorted(rows, key=lambda row: row[:3])


def _rust_row(value: dict) -> bytes:
    declaration = b""
    if (record := value.get("records")) and isinstance(record[1], bytes):
        key, declaration, modules = record
        value = {**value, "records": [key, zlib.crc32(declaration), modules]}
    fields = zlib.compress(pickle.dumps(value, protocol=5), level=1)
    # The declaration is already compressed. Keep its bytes beside the fields, with its checksum inside them.
    return len(fields).to_bytes(4, "big") + fields + declaration


def _read_rust_row(value: bytes) -> dict:
    split = 4 + int.from_bytes(value[:4], "big")
    row = GraphReader(io.BytesIO(zlib.decompress(value[4:split]))).load()
    if not isinstance(row, dict):
        raise TypeError("Rust cache row is not a mapping")
    if (record := row.get("records")) and isinstance(record[1], int):
        declaration = value[split:]
        if record[1] != zlib.crc32(declaration):
            raise ValueError("Rust declaration row failed its checksum")
        record[1] = declaration
    elif len(value) != split:
        raise ValueError("Rust cache row has unexpected declaration bytes")
    return row


def _kept(graph: KnowledgeGraph) -> Iterator[tuple[str, str | bytes]]:
    """Encode one row at a time so the serialized Rust files never need to coexist."""
    for name, value in graph.kept_for_updates().items():
        if name == "kept":
            value = value.copy()
            for language in sorted(value):
                data = value[language]
                if isinstance(data, dict) and data.keys() == {"syntax"}:
                    for path, row in sorted(data["syntax"].items()):
                        yield f"{_SYNTAX_FILE}{language}:{path}", row
                    del value[language]
        rust = value.get("rust") if name == "kept" else None
        if not isinstance(rust, dict) or not all(isinstance(rust.get(field), dict) for field in _RUST_FILE_FIELDS):
            yield name, json.dumps(value)
            continue
        files = {field: rust[field] for field in _RUST_FILE_FIELDS}
        header = {field: data for field, data in rust.items() if field not in files}
        yield name, json.dumps({field: data for field, data in value.items() if field != "rust"})
        yield _RUST_HEADER, _rust_row(header)
        for path in sorted(set().union(*files.values())):
            row = {field: data[path] for field, data in files.items() if path in data}
            if "reads" in row:
                # Positions in the shared list can move after any file changes. Store the names so unrelated rows stay equal.
                row["reads"] = [rust["entries"][at] for at in row["reads"]]
            yield _RUST_FILE + path, _rust_row(row)


def _read_kept(rows: Iterable[tuple[str, str | bytes]]) -> tuple[dict[str, Any], set[str]]:
    """Restore one logical Rust value from rows ordered by name, including the old single-row format."""
    kept: dict[str, Any] = {}
    keys = set()
    files: dict[str, dict] | None = None
    positions: dict[tuple, int] = {}
    for name, text in rows:
        keys.add(name)
        if name.startswith(_SYNTAX_FILE):
            language, sep, path = name.removeprefix(_SYNTAX_FILE).partition(":")
            if language and sep and isinstance(text, bytes):
                kept["kept"].setdefault(language, {"syntax": {}})["syntax"][path] = text
            continue
        if name == _RUST_HEADER:
            try:
                if not isinstance(text, bytes):
                    continue
                rust = _read_rust_row(text)
                positions = {tuple(entry): at for at, entry in enumerate(rust["entries"])}
            except _DAMAGED_RUST:
                continue
            files = {field: {} for field in _RUST_FILE_FIELDS}
            kept["kept"]["rust"] = {**rust, **files}
            continue
        if name.startswith(_RUST_FILE):
            if files is None:
                continue
            try:
                value = _read_rust_row(text) if isinstance(text, bytes) else json.loads(text)
                if not value or value.keys() - files.keys():
                    continue
                if "reads" in value:
                    value["reads"] = [positions[tuple(entry)] for entry in value["reads"]]
            except _DAMAGED_RUST:
                continue
            path = name.removeprefix(_RUST_FILE)
            for field, data in value.items():
                files[field][path] = data
        else:
            kept[name] = value = json.loads(text)
            if name == "kept":
                if not isinstance(value, dict):
                    raise TypeError("Kept graph state is not an object")
                rust = value.get("rust")
                if isinstance(rust, dict) and "records" in rust and rust["records"] is None:
                    positions = {tuple(entry): at for at, entry in enumerate(rust["entries"])}
                    files = {field: {} for field in _RUST_FILE_FIELDS}
                    rust.update(files)
    return kept, keys


def _values(texts: Iterable[str | None]) -> list[Any]:
    """The values of many JSON texts, read in one go."""
    return json.loads(f"[{','.join(text or 'null' for text in texts)}]")


def _changed(values: list[Any], texts: list[str | None]) -> list[int]:
    """The places where a value is no longer what the text beside it says. Nearly all are, so whole blocks are compared
    first: the JSON of a list is that of its values, put together."""
    changed = []
    for start in range(0, len(values), _BLOCK):
        block, old = values[start : start + _BLOCK], [text or "null" for text in texts[start : start + _BLOCK]]
        if json.dumps(block) != f"[{', '.join(old)}]":
            changed += [start + at for at, (value, text) in enumerate(zip(block, old, strict=True)) if json.dumps(value) != text]
    return changed


@contextmanager
def _without_the_collector() -> Iterator[None]:
    """Python's collector walks all new objects again and again while a graph is made, and none of them can go yet."""
    was_on = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_on:
            gc.enable()


class _Held(NamedTuple):
    """The rows of the file as :meth:`GraphStore.read` found them."""

    nodes: dict[str, tuple[Any, ...]]  # by id: the number, then the columns
    links: dict[tuple[str, str, EdgeType], tuple[Any, ...]]  # by the ids of the ends and the type
    kept: set[str]  # row names only: SQLite can compare values without holding a second copy


class GraphStore:
    """The graph in one database file, open for reading or for writing."""

    def __init__(self, db_path: str | Path) -> None:
        # `<state>/graph.db` names the published revision, never a file of its own. Paths inside a revision or staging
        # dir, and the legacy layout, resolve to themselves.
        self._path = resolve_graph(db_path)
        self.read_only = False
        self._kept: dict[Hashable, Any] = {}  # see `once`
        self._making = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._held: _Held | None = None  # for :meth:`update`

    @property
    def path(self) -> Path:
        """The database file this store opens: a published revision's ``graph.db``, resolved once, here. The
        build's other files for that revision (the manifest, the search indexes) sit beside it."""
        return self._path

    def init_db(self, read_only: bool = False) -> None:
        """Open the file. For writing (the default) it is made when it is not there; servers and commands open it
        ``read_only``. :class:`UnreadableDatabase` for a file that holds anything else, which is left as it is."""
        self.read_only = read_only
        self.close()
        try:
            conn = self._conn = self._connect("mode=rwc")
            conn.execute("PRAGMA trusted_schema = OFF")  # nothing in the file itself calls our functions
            made = {sql for (sql,) in conn.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL")}
        except sqlite3.DatabaseError:
            if self._conn is None and not read_only:  # nothing can be written there, and SQLite says why
                raise
            made = None
        if made == set() and not read_only:
            self.bulk_load(KnowledgeGraph())
        elif made != {*_TABLES, *_INDEXES}:
            self.close()
            raise UnreadableDatabase(self._path)

    def _connect(self, how: str) -> sqlite3.Connection:
        return question.connect(self._uri(how))

    def _uri(self, how: str) -> str:
        """The file, opened *how*, or for reading alone when the store is ``read_only``."""
        if self.read_only:
            # immutable: nobody changes a published file. SQLite then takes no lock and reads no journal that lies beside it.
            how = "mode=ro&immutable=1"
        return f"{self._path.resolve().as_uri()}?{how}"

    def is_readable(self) -> bool:
        """Whether the file is there and holds a graph that this version can read."""
        if not self._path.is_file():
            return False
        try:
            with GraphStore(self._path) as store:
                store.init_db(read_only=True)
        except UnreadableDatabase:
            return False
        return True

    def close(self) -> None:
        """Close the file (idempotent)."""
        if self._conn is not None:
            self._conn.close()
        self._conn = None
        self._held = None
        self._kept.clear()

    def __enter__(self) -> GraphStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _connection(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("The graph is not open. Call init_db() first.")
        return self._conn

    @contextmanager
    def _unless_damaged(self) -> Iterator[None]:
        """SQLite reads a page when it needs it: damage behind the first one shows at a question, not when the file is opened."""
        try:
            yield
        except sqlite3.DatabaseError as exc:
            if getattr(exc, "sqlite_errorcode", 0) & 0xFF in _DAMAGED:  # the lowest byte is the kind of error
                raise UnreadableDatabase(self._path) from exc
            raise

    # -- asking ---------------------------------------------------------------------------------------------------

    def once(self, what: Hashable, make: Callable[[], T]) -> T:
        """What is worked out from the rows of a graph is kept while it is open: ``make`` runs once for ``what``, however many ask at a time.
        Only of one that is open for reading alone, which nobody changes; of another it is made each time."""
        if not self.read_only:
            return make()
        with self._making:
            if what not in self._kept:
                self._kept[what] = make()
            return self._kept[what]

    def query(self, sql: str, parameters: Mapping[str, Any] | None = None) -> list[tuple[Any, ...]]:
        """The rows of one question. A parameter that is a list is read with :func:`among`."""
        given = {name: json.dumps(list(v)) if isinstance(v, (list, tuple, set)) else v for name, v in (parameters or {}).items()}
        with self._unless_damaged():
            return self._connection().execute(sql, given).fetchall()

    def ask(self, sql: str, most: int) -> tuple[list[str], list[tuple[Any, ...]], bool]:
        """A question that somebody else wrote: one ``SELECT``, which can do nothing but read the graph
        (:mod:`code_intel.question`). The names of the columns, at most *most* rows and :data:`LARGEST_REPLY` of them, and
        whether there are more. :class:`BadQuestion` says why there is no answer. The caller waits."""
        self._connection()
        # its own clock is for when nobody waits here
        limits = {"room": LARGEST_REPLY, "memory": MOST_MEMORY, "seconds": LONGEST_QUESTION_S + 1}
        folder, disk = _room_to_sort()
        asked = json.dumps({"uri": self._uri("mode=ro"), "sql": sql, "most": most, "disk": disk, **limits}).encode()
        command = [sys.executable, "-I", "-S", "-B", question.__file__]
        try:
            done = subprocess.run(command, input=asked, capture_output=True, timeout=LONGEST_QUESTION_S, env={**folder, **os.environ})
        except subprocess.TimeoutExpired as exc:
            raise BadQuestion(f"ended after {LONGEST_QUESTION_S:g} seconds") from exc
        if done.returncode != 0:
            raise BadQuestion(f"it ended without an answer (exit code {done.returncode})")
        reply = json.loads(done.stdout)
        if "error" in reply:
            kind = (reply["code"] or 0) & 0xFF  # the lowest byte is the kind of error
            if kind in _DAMAGED or not self._path.is_file():
                raise UnreadableDatabase(self._path)
            if reply["code"] in (sqlite3.SQLITE_IOERR_WRITE, sqlite3.SQLITE_FULL):
                raise BadQuestion(f"it sorts more than there is room for on the disk, {LARGEST_SORT >> 30} GB at most")
            refused = kind == sqlite3.SQLITE_AUTH
            raise BadQuestion("only a SELECT may run here" if refused else reply["error"], refused=refused)
        if not reply["columns"]:
            raise BadQuestion("there is no SELECT in it")
        if reply["more"] and not reply["rows"]:
            raise BadQuestion(f"one row of it holds more than {LARGEST_REPLY >> 20} MB")
        return reply["columns"], [tuple(row) for row in reply["rows"]], reply["more"]

    def find_node(self, node_id: str) -> tuple[Any, ...] | None:
        """The row of a symbol (:data:`SYMBOL_COLUMNS`), or None for an id the graph does not have."""
        rows = self.query(f"SELECT {SYMBOL_COLUMNS} FROM CodeNode WHERE id = :id", {"id": node_id})
        return rows[0] if rows else None

    def symbol_table(self) -> pyarrow.Table:
        """Every symbol: its number in the database, then its columns."""
        kinds = [kind.split()[0] for kind in _COLUMNS.values()]
        return self._table(f"SELECT num, {SYMBOL_COLUMNS} FROM CodeNode ORDER BY num", ["INTEGER", *kinds])

    def link_table(self) -> pyarrow.Table:
        """Every link: the numbers of its two symbols, its type, its confidence and its metadata."""
        return self._table("SELECT source, target, type, confidence, metadata FROM Link", ["INTEGER", "INTEGER", "TEXT", "REAL", "TEXT"])

    def _table(self, sql: str, kinds: list[str]) -> pyarrow.Table:
        import pyarrow as pa  # it costs a process 40 ms and more, and only the server needs it

        types = {"INTEGER": pa.int64(), "TEXT": pa.string(), "BOOLEAN": pa.bool_(), "REAL": pa.float64()}
        rows = self.query(sql)
        columns = zip(*rows, strict=True) if rows else [()] * len(kinds)
        arrays = [pa.array(column, types[kind]) for column, kind in zip(columns, kinds, strict=True)]
        return pa.table(arrays, names=[str(i) for i in range(len(kinds))])

    # -- writing --------------------------------------------------------------------------------------------------

    @contextmanager
    def _transaction(self, *, check_links: bool) -> Iterator[sqlite3.Connection]:
        """All of it is stored, or nothing. ``check_links``: refuse to delete a symbol that still has a link."""
        conn = self._connection()
        conn.execute(f"PRAGMA foreign_keys = {int(check_links)}")
        conn.execute("BEGIN IMMEDIATE")
        try:
            with self._unless_damaged():
                yield conn
                conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    def bulk_load(self, graph: KnowledgeGraph) -> None:
        """Store the whole graph in place of what is there. An edge without both its symbols is left out."""
        with self._transaction(check_links=False) as conn:
            for kind, name in (
                ("VIEW", "CodeRelation"),
                ("TABLE", "Link"),
                ("TABLE", "CodeNode"),
                ("TABLE", "FileWords"),
                ("TABLE", "Kept"),
            ):
                conn.execute(f"DROP {kind} IF EXISTS {name}")
            for table in _TABLES:
                conn.execute(table)
            number = {node.id: num for num, node in enumerate(graph.iter_nodes(), 1)}
            conn.executemany(_INSERT_NODE, ((number[node.id], *_node_row(node)) for node in graph.iter_nodes()))
            conn.executemany(_INSERT_LINK, _link_rows(kept_edges(graph.iter_edges(), graph.node_ids()).values(), number))
            conn.executemany(_KEEP, _kept(graph))
            for index in _INDEXES:
                conn.execute(index)

    def renew_coupling(self, couple: Callable[[KnowledgeGraph], KnowledgeGraph]) -> int:
        """When only history changed, the coupling stage needs just the file nodes. Return the new link count."""
        graph, numbers = KnowledgeGraph(), {}
        for num, key, name, path, metadata in self.query(
            "SELECT num, id, name, file_path, metadata FROM CodeNode WHERE kind = :file ORDER BY id", {"file": NodeKind.FILE}
        ):
            numbers[key] = num
            graph.add_node(Node(key, name, NodeKind.FILE, path, metadata=json.loads(metadata) if metadata else None))
        rows = _link_rows(couple(graph).iter_edges(), numbers)
        with self._transaction(check_links=True) as conn:
            conn.execute("DELETE FROM Link WHERE type = ?", (EdgeType.COUPLED_WITH,))
            conn.executemany(_INSERT_LINK, rows)
            return int(conn.execute("SELECT count(*) FROM Link").fetchone()[0])

    def move_words(self, stamps: Iterable[tuple[str, str, str]]) -> None:
        """Move word rows to another checkout only when they bear the stamp of the verified source."""
        with self._transaction(check_links=False) as conn:
            conn.executemany("UPDATE FileWords SET stamp = ? WHERE path = ? AND stamp = ?", stamps)

    def renew_words(self, rows: Iterable[tuple[str, str, str | None, bytes | None]], gone: Iterable[str]) -> None:
        """Store these rows of ``FileWords`` in place of those of the same files, and none of the files that are ``gone``."""
        with self._transaction(check_links=False) as conn:
            conn.executemany("DELETE FROM FileWords WHERE path = ?", ((path,) for path in gone))
            conn.executemany("REPLACE INTO FileWords VALUES (?, ?, ?, ?)", rows)

    def read(self) -> KnowledgeGraph:
        """The graph as a build left it: every symbol and link with all its values, the symbols by id and the links by the ids
        of their ends and their type. After it, :meth:`update` changes only the rows that differ."""
        try:
            return self._read()
        except (ValueError, KeyError, TypeError) as exc:  # damage that SQLite does not see: a text that is no JSON, a link to no symbol
            raise UnreadableDatabase(self._path) from exc

    def _read(self) -> KnowledgeGraph:
        conn = self._connection()
        with self._unless_damaged(), _without_the_collector():
            rows = conn.execute(f"SELECT num, {SYMBOL_COLUMNS} FROM CodeNode ORDER BY id").fetchall()
            decorators, metadata = _values(row[11] for row in rows), _values(row[17] for row in rows)
            nodes = {
                row[1]: Node(row[1], row[2], _KINDS[row[3]], *(*row[4:11], listed, *row[12:16], values))
                for row, listed, values in zip(rows, decorators, metadata, strict=True)
            }
            place = {row[0]: at for at, row in enumerate(rows)}
            links = conn.execute("SELECT source, target, type, confidence, metadata FROM Link").fetchall()
            links.sort(key=lambda link: (place[link[0]], place[link[1]], link[2]))
            ids = {row[0]: row[1] for row in rows}
            by_key = {(ids[link[0]], ids[link[1]], _TYPES[link[2]]): link for link in links}
            edges = [
                Edge(*key, link[3], values) for (key, link), values in zip(by_key.items(), _values(link[4] for link in links), strict=True)
            ]
            kept, kept_names = _read_kept(conn.execute("SELECT name, value FROM Kept ORDER BY name"))
            self._held = _Held({row[1]: row for row in rows}, by_key, kept_names)
            return KnowledgeGraph.as_stored(nodes, edges, kept)

    def update(self, graph: KnowledgeGraph) -> RowChanges:
        """Store what became of the graph that :meth:`read` gave, by changing only the rows that differ. An edge without both
        its symbols is left out. Returns what differed."""
        held, self._held = self._held, None
        if held is None:
            raise RuntimeError("Nothing was read that could be updated. Call read() first, or bulk_load().")
        with _without_the_collector():
            changed, alike = [], []
            for node in graph.iter_nodes():
                row = held.nodes.get(node.id)
                if row is None or (*row[1:11], *row[12:16]) != _plain(node):
                    changed.append(node)
                else:
                    alike.append((node, row))
            changed += [alike[at][0] for at in _changed([n.metadata for n, _ in alike], [row[17] for _, row in alike])]
            changed += [alike[at][0] for at in _changed([n.decorators for n, _ in alike], [row[11] for _, row in alike])]
            number = {i: row[0] for i, row in held.nodes.items() if graph.get_node(i) is not None}
            gone = [row[0] for i, row in held.nodes.items() if i not in number]
            now = kept_edges(graph.iter_edges(), graph.node_ids())
            same = [key for key, edge in now.items() if (row := held.links.get(key)) is not None and row[3] == edge.confidence]
            other = _changed([now[key].metadata for key in same], [held.links[key][4] for key in same])
            untouched = {*same} - {same[at] for at in other}
            new = [edge for key, edge in now.items() if key not in untouched]
            old = [row[:3] for key, row in held.links.items() if key not in untouched]
        with self._transaction(check_links=True) as conn:
            conn.executemany(_DELETE_LINK, old)
            conn.executemany("DELETE FROM CodeNode WHERE num = ?", ((num,) for num in gone))
            for node in {node.id: node for node in changed}.values():
                if node.id in number:  # it keeps its number, and with it the links that did not change
                    conn.execute(_UPDATE_NODE, (*_node_row(node), number[node.id]))
                else:
                    number[node.id] = conn.execute(_INSERT_NODE, (None, *_node_row(node))).lastrowid or 0
            conn.executemany(_INSERT_LINK, _link_rows(new, number))
            gone_kept = {name for name in held.kept if name == _RUST_HEADER or name.startswith((_RUST_FILE, _SYNTAX_FILE))}

            def kept_rows() -> Iterator[tuple[str, str | bytes]]:
                for name, value in _kept(graph):
                    gone_kept.discard(name)
                    yield name, value

            conn.executemany(_KEEP_CHANGED, kept_rows())
            conn.executemany("DELETE FROM Kept WHERE name = ?", ((name,) for name in gone_kept))
        return RowChanges(
            nodes=tuple(changed),
            renamed=frozenset(node.id for node in changed if node.id in held.nodes and held.nodes[node.id][2] != node.name),
            nodes_gone=tuple(sorted(i for i in held.nodes if graph.get_node(i) is None)),
            links=tuple(new),
            links_gone=tuple(sorted(key for key in held.links if key not in now)),
        )
