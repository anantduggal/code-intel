from __future__ import annotations

import contextlib
import json
import logging
import os
import random
from collections.abc import Iterable
from dataclasses import fields
from pathlib import Path
from typing import Any, cast

import kuzu

from code_intel.constants import EdgeType, NodeKind
from code_intel.cypher_conditions import with_safe_conditions
from code_intel.graph import KnowledgeGraph, outranks
from code_intel.models import Edge, GraphDelta, Node

logger = logging.getLogger(__name__)

# Bound temporary Arrow buffers independently of the DELETE parameter limit.
_COPY_ROWS = 1_000_000
_BATCH_SIZE = 2000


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


#: Address space Kuzu reserves for each open database. Kuzu's default, 8 TB, exhausts a process after about 14
#: opens ("Mmap for size 8796093022208 failed"). 64 GiB allows hundreds and is ~40x the largest graph we build
#: (Django, 1.5 GB). Override with CODE_INTEL_KUZU_MAX_DB_SIZE (bytes; Kuzu requires a power of two).
DEFAULT_MAX_DB_SIZE = 1 << 36
MAX_DB_SIZE_ENV = "CODE_INTEL_KUZU_MAX_DB_SIZE"


def max_db_size() -> int:
    raw = os.environ.get(MAX_DB_SIZE_ENV, "").strip()
    if not raw:
        return DEFAULT_MAX_DB_SIZE
    try:
        size = int(raw)
    except ValueError:
        size = 0
    if size <= 0 or size & (size - 1):
        logger.warning("%s=%r is not a power of two in bytes; using %d", MAX_DB_SIZE_ENV, raw, DEFAULT_MAX_DB_SIZE)
        return DEFAULT_MAX_DB_SIZE
    return size


def _buffer_pool_size(path: str | Path, read_only: bool) -> int:
    """The buffer pool for one open: bounded for a reader of a small graph, Kuzu's native sizing otherwise.

    A reader of an existing graph up to 1 GiB gets four times the file, at least 512 MiB, so a host with a lot of RAM
    does not size every reader and revision swap for itself. A writer always gets native sizing: it may reload whole
    tables (a broad delta) or bulk-load the graph again (the fallback), and that COPY working set is unknown at open.
    Bounded, VS Code's incremental builds and then their fallback failed with "Buffer manager exception: ... buffer
    pool is full", and so did 1 of 40 click steps. New and large databases get native sizing either way.
    """
    if not read_only:
        return 0
    try:
        size = Path(path).stat().st_size
    except OSError:
        return 0
    if not size or size > 1 << 30:
        return 0
    return max(512 << 20, 4 * size)


def open_database(path: str | Path, read_only: bool = False) -> kuzu.Database:
    """Every Kuzu database in code-intel is opened here, with a bounded address-space reservation."""
    return kuzu.Database(
        str(path), read_only=read_only, max_db_size=max_db_size(), buffer_pool_size=_buffer_pool_size(path, read_only),
        # Kuzu 0.11.3 can change a packed string index's bit width when appending a null without
        # repacking the old rows. A later scan then reads other symbols' values or past the file.
        compression=False,
        # COPY allocates buffers per worker. Limit the writer's concurrency on large hosts
        # instead of shrinking its buffer pool, which can make a broad refresh fail.
        max_num_threads=0 if read_only else min(2, os.cpu_count() or 1),
    )


#: What a node says, in the columns of the table; ``repo`` is derived from it.
_NODE_COLUMNS = tuple(column.name for column in fields(Node))


class KuzuAdapter:
    """Persistence layer for the code knowledge graph using KuzuDB.

    Persists an in-memory KnowledgeGraph to disk via bulk_load() and provides
    Cypher query capabilities for the MCP server and web explorer.
    """

    def __init__(self, db_path: str | Path) -> None:
        from code_intel.freshness.revisions import resolve_graph

        # `<state>/graph.db` names the published revision, never a file of its own: opening it in place would
        # create an empty database (read-write) or fail (read-only). Paths inside a revision or staging dir,
        # and the legacy layout, resolve to themselves.
        self._db_path = str(resolve_graph(db_path))
        self.read_only = False
        self._db: kuzu.Database | None = None
        self._conn: kuzu.Connection | None = None

    @property
    def path(self) -> Path:
        """The database file this adapter opens: a published revision's ``graph.db``, resolved once, here. The
        build's other files for that revision (``graph.pickle``, the manifest) sit beside it."""
        return Path(self._db_path)

    def init_db(self, read_only: bool = False) -> None:
        """Open the database. Read-write (the default) also creates the schema; servers open it ``read_only``."""
        self._db = open_database(self._db_path, read_only=read_only)
        self.read_only = read_only
        self._conn = kuzu.Connection(self._db)
        if not read_only:
            self._create_schema()

    def close(self) -> None:
        """Close the connection and the database (idempotent). Their address space is released now, not at GC."""
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        if self._db is not None:
            self._db.close()
            self._db = None

    def __enter__(self) -> KuzuAdapter:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _create_schema(self) -> None:
        """Create CodeNode and CodeRelation tables if they don't exist."""
        conn = self._get_conn()
        conn.execute(
            "CREATE NODE TABLE IF NOT EXISTS CodeNode("
            "    id STRING PRIMARY KEY,"
            "    name STRING,"
            "    kind STRING,"
            "    file_path STRING,"
            "    start_line INT64,"
            "    end_line INT64,"
            "    docstring STRING,"
            "    size_bytes INT64,"
            "    line_count INT64,"
            "    qualified_name STRING,"
            "    decorators STRING,"
            "    parameters STRING,"
            "    is_async BOOLEAN,"
            "    is_test BOOLEAN,"
            "    source STRING,"
            "    repo STRING,"
            "    metadata STRING"
            ")"
        )
        conn.execute(
            "CREATE REL TABLE IF NOT EXISTS CodeRelation("
            "    FROM CodeNode TO CodeNode,"
            "    type STRING,"
            "    confidence DOUBLE DEFAULT 1.0,"
            "    metadata STRING"
            ")"
        )

    def bulk_load(self, graph: KnowledgeGraph) -> None:
        """Load nodes before relations, skipping unresolved endpoints."""
        self._copy_nodes(graph.nodes())
        self._copy_edges(graph.iter_edges(), graph.node_ids())

    def nodes(self) -> KnowledgeGraph:
        """The stored nodes without their links: enough to make a search of a graph beside which no index lies."""
        graph = KnowledgeGraph()
        columns = ", ".join(f"n.{name}" for name in _NODE_COLUMNS)
        for row in self.query(f"MATCH (n:CodeNode) RETURN {columns} ORDER BY n.id"):
            stored = dict(zip(_NODE_COLUMNS, row, strict=True))
            read = {name: json.loads(text) if (text := stored[name]) is not None else None for name in ("decorators", "metadata")}
            graph.add_node(Node(**{**stored, **read, "kind": NodeKind(stored["kind"])}))
        return graph

    def _copy_nodes(self, nodes: list[Node]) -> None:
        """Use typed Arrow arrays even when an entire column is null."""
        import pyarrow as pa

        conn = self._get_conn()
        for start in range(0, len(nodes), _COPY_ROWS):
            batch = nodes[start:start + _COPY_ROWS]
            metadata = [json.dumps(n.metadata) if n.metadata is not None else None for n in batch]
            node_table = pa.table({
                "id": [n.id for n in batch],
                "name": [n.name for n in batch],
                "kind": [n.kind.value for n in batch],
                "file_path": [n.file_path for n in batch],
                "start_line": pa.array([n.start_line for n in batch], pa.int64()),
                "end_line": pa.array([n.end_line for n in batch], pa.int64()),
                "docstring": pa.array([n.docstring for n in batch], pa.string()),
                "size_bytes": pa.array([n.size_bytes for n in batch], pa.int64()),
                "line_count": pa.array([n.line_count for n in batch], pa.int64()),
                "qualified_name": pa.array([n.qualified_name for n in batch], pa.string()),
                "decorators": pa.array([json.dumps(n.decorators) if n.decorators is not None else None
                                        for n in batch], pa.string()),
                "parameters": pa.array([n.parameters for n in batch], pa.string()),
                "is_async": pa.array([n.is_async for n in batch], pa.bool_()),
                "is_test": pa.array([n.is_test for n in batch], pa.bool_()),
                "source": pa.array([n.source for n in batch], pa.string()),
                "repo": [_derive_repo(n.id, n.kind.value, meta) for n, meta in zip(batch, metadata)],
                "metadata": pa.array(metadata, pa.string()),
            })
            conn.execute("COPY CodeNode FROM node_table")
            del node_table  # COPY resolves this local by name. Free it before the next batch.

    def _copy_edges(self, edges: Iterable[Edge], node_ids: set[str]) -> int:
        """Keep one edge per triple, as ``outranks`` ranks them."""
        import pyarrow as pa

        best: dict[tuple[str, str, EdgeType], Edge] = {}
        dangling = 0
        for edge in edges:
            if edge.source_id not in node_ids or edge.target_id not in node_ids:
                dangling += 1
                continue
            key = (edge.source_id, edge.target_id, edge.type)
            previous = best.get(key)
            if previous is None or outranks(edge, previous):
                best[key] = edge
        if dangling:
            logger.warning("Filtered %d dangling edges (unresolved/external targets)", dangling)

        conn = self._get_conn()
        unique = list(best.values())
        for start in range(0, len(unique), _COPY_ROWS):
            batch = unique[start:start + _COPY_ROWS]
            edge_table = pa.table({
                "from": [e.source_id for e in batch],
                "to": [e.target_id for e in batch],
                "type": [e.type.value for e in batch],
                "confidence": pa.array([e.confidence for e in batch], pa.float64()),
                "metadata": [json.dumps(e.metadata) for e in batch],
            })
            conn.execute("COPY CodeRelation FROM edge_table")
            del edge_table
        return len(unique)

    def drop_and_recreate(self) -> None:
        """An empty database with the schema, in a new file: Kuzu 0.11.3 keeps the rows it deletes in the old one."""
        self.close()
        for name in (self.path.name, f"{self.path.name}.wal"):
            self.path.with_name(name).unlink(missing_ok=True)
        self.init_db()

    def query(self, cypher: str, parameters: dict[str, Any] | None = None) -> list[list[Any]]:
        """Execute parameterized Cypher and return results as list of rows."""
        # Kuzu gives a row as a dict only after ``rows_as_dict``, which nothing here calls.
        return cast("list[list[Any]]", self._execute(cypher, parameters).get_all())

    def _execute(self, cypher: str, parameters: dict[str, Any] | None = None) -> kuzu.QueryResult:
        """Run one query, with its conditions in the form that Kuzu tests on the right rows."""
        result = self._get_conn().execute(with_safe_conditions(cypher), parameters or {})
        if isinstance(result, list):
            raise TypeError("Multiple statements not supported; pass a single Cypher query.")
        return result

    def read_columns(self, cypher: str):
        """Export one scan without building a Python list per result row."""
        with self._execute(cypher) as result:
            return result.get_as_arrow()

    def find_node(self, node_id: str) -> list[Any] | None:
        """Find a node by ID. Returns the row or None if not found."""
        rows = self.query("MATCH (n:CodeNode) WHERE n.id = $node_id RETURN n.*", {"node_id": node_id})
        return rows[0] if rows else None

    def find_edges_by_type(self, edge_type: EdgeType) -> list[list[Any]]:
        """Find all edges of a given type."""
        return self.query(
            "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) WHERE r.type = $edge_type RETURN a.id, r.type, r.confidence, r.metadata, b.id",
            {"edge_type": edge_type.value},
        )

    def find_neighbors(self, node_id: str) -> list[list[Any]]:
        """Find all neighbors of a node (both incoming and outgoing)."""
        return self.query(
            "MATCH (a:CodeNode)-[r:CodeRelation]-(b:CodeNode) WHERE a.id = $node_id RETURN b.id, b.name, b.kind, r.type, r.confidence",
            {"node_id": node_id},
        )

    def query_read_only(self, cypher: str, parameters: dict[str, Any] | None = None) -> list[list[Any]]:
        """Execute Cypher in a read-only transaction (safety net for cypher tool).

        Wraps the query in ``BEGIN TRANSACTION READ ONLY`` / ``COMMIT`` to
        ensure no writes can occur even if keyword rejection is bypassed.

        Args:
            cypher: The Cypher query to execute.
            parameters: Optional query parameters.

        Returns:
            List of result rows.

        Raises:
            TypeError: If multiple statements are passed.
            Exception: Re-raises any KuzuDB execution error after rollback.
        """
        conn = self._get_conn()
        conn.execute("BEGIN TRANSACTION READ ONLY")
        try:
            rows = self._execute(cypher, parameters).get_all()
            conn.execute("COMMIT")
            return rows
        except Exception:
            with contextlib.suppress(RuntimeError):  # Kuzu has ended the transaction already when a query fails
                conn.execute("ROLLBACK")
            raise

    def delta_load(self, delta: GraphDelta, graph: KnowledgeGraph) -> None:
        """Apply a GraphDelta to KuzuDB via batch DELETE, COPY FROM, and UNWIND SET.

        Orchestrates 4 steps:
        1. DETACH DELETE removed nodes (cascades to connected edges)
        2. COPY FROM added nodes (reuses _copy_nodes)
        3. COPY FROM added edges (dedup + dangling filter, reuses _copy_edges)
        4. UNWIND SET for metadata-only modifications

        Args:
            delta: The structural diff to apply.
            graph: Target graph, retained for compatibility with existing callers.
        """
        import time

        conn = self._get_conn()
        t0 = time.time()

        # Step 1: DETACH DELETE removed nodes (batch by _BATCH_SIZE)
        if delta.removed_node_ids:
            for i in range(0, len(delta.removed_node_ids), _BATCH_SIZE):
                batch_ids = delta.removed_node_ids[i : i + _BATCH_SIZE]
                self.query(
                    "MATCH (n:CodeNode) WHERE n.id IN $ids DETACH DELETE n",
                    {"ids": batch_ids},
                )

        t1 = time.time()
        logger.info("Delta step 1 (DETACH DELETE %d nodes): %.1fs", len(delta.removed_node_ids), t1 - t0)

        self._copy_nodes(delta.added_nodes)
        t2 = time.time()
        logger.info("Delta step 2 (COPY FROM %d nodes): %.1fs", len(delta.added_nodes), t2 - t1)

        # Incremental walks can contain folders that were never persisted.
        added_count = 0
        if delta.added_edges:
            stored_ids = {row[0] for row in self.query("MATCH (n:CodeNode) RETURN n.id")}
            added_count = self._copy_edges(delta.added_edges, stored_ids)
        t3 = time.time()
        logger.info("Delta step 3 (COPY FROM %d edges): %.1fs", added_count, t3 - t2)

        # Step 4: Batch SET for metadata-only modifications (UNWIND per D-13)
        if delta.modified_nodes:
            updates = [{"id": n.id, "meta": json.dumps(n.metadata) if n.metadata else None} for n in delta.modified_nodes]
            conn.execute(
                "UNWIND $updates AS upd MATCH (n:CodeNode) WHERE n.id = upd.id SET n.metadata = upd.meta",
                {"updates": updates},
            )

        t4 = time.time()
        logger.info("Delta step 4 (UNWIND SET %d modified): %.1fs", len(delta.modified_nodes), t4 - t3)

        logger.info(
            "Delta applied in %.1fs: %d nodes removed, %d added, %d modified, %d edges added",
            t4 - t0,
            len(delta.removed_node_ids),
            len(delta.added_nodes),
            len(delta.modified_nodes),
            added_count,
        )

    def _sanity_check(self, graph: KnowledgeGraph) -> bool:
        """Validate KuzuDB state matches in-memory graph via count + spot-check.

        1. Count check: compare KuzuDB node count with graph.node_count
        2. Spot-check: sample up to 50 random nodes and verify kind/name/file_path match

        Returns:
            True if count matches AND zero mismatches in spot-check.
        """
        conn = self._get_conn()

        # Count check
        result = conn.execute("MATCH (n:CodeNode) RETURN count(n)")
        kuzu_count = result.get_all()[0][0]
        if kuzu_count != graph.node_count:
            logger.warning(
                "Sanity check FAILED: KuzuDB has %d nodes, graph has %d",
                kuzu_count,
                graph.node_count,
            )
            return False

        # Spot-check: sample up to 50 random nodes
        all_ids = list(graph.node_ids())
        sample_size = min(50, len(all_ids))
        if sample_size == 0:
            return True

        sample_ids = random.sample(all_ids, sample_size)
        mismatches = 0
        for nid in sample_ids:
            rows = conn.execute(
                "MATCH (n:CodeNode) WHERE n.id = $id RETURN n.kind, n.name, n.file_path",
                {"id": nid},
            ).get_all()
            if not rows:
                logger.warning("Sanity check: node %s missing from KuzuDB", nid)
                mismatches += 1
                continue
            kuzu_kind, kuzu_name, kuzu_file_path = rows[0]
            graph_node = graph.get_node(nid)
            if graph_node is None:
                mismatches += 1
                continue
            if kuzu_kind != graph_node.kind.value:
                logger.warning("Sanity check: node %s kind mismatch: %s vs %s", nid, kuzu_kind, graph_node.kind.value)
                mismatches += 1
            if kuzu_name != graph_node.name:
                logger.warning("Sanity check: node %s name mismatch: %s vs %s", nid, kuzu_name, graph_node.name)
                mismatches += 1
            if kuzu_file_path != graph_node.file_path:
                logger.warning("Sanity check: node %s file_path mismatch: %s vs %s", nid, kuzu_file_path, graph_node.file_path)
                mismatches += 1

        if mismatches > 0:
            logger.warning("Sanity check FAILED: %d mismatches in %d spot-checked nodes", mismatches, sample_size)
            return False

        return True

    def _get_conn(self) -> kuzu.Connection:
        """Get the active connection, raising if not initialized."""
        if self._conn is None:
            raise RuntimeError("Database not initialized. Call init_db() first.")
        return self._conn
