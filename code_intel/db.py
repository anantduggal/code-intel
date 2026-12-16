from __future__ import annotations

import json
import logging
import os
import random
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from code_intel.freshness.delta import StorageDelta

import kuzu

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, GraphDelta, Node

logger = logging.getLogger(__name__)

# Bound temporary Arrow buffers independently of the DELETE parameter limit.
_COPY_ROWS = 1_000_000
_BATCH_SIZE = 2000


def _derive_repo(node_id: str, kind_value: str, metadata_json: str | None) -> str:
    """Derive the repo classification for a node.

    Rules:
    - frontend/ prefix -> "fe"
    - FeatureFlag with metadata.repo -> use that value ("cross", "fe", or "be")
    - Everything else -> "be"
    """
    if node_id.startswith("frontend/"):
        return "fe"
    if kind_value == NodeKind.FEATURE_FLAG.value and metadata_json is not None:
        meta = json.loads(metadata_json)
        repo = meta.get("repo")
        if repo:
            return repo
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


def open_database(path: str | Path, read_only: bool = False) -> kuzu.Database:
    """Every Kuzu database in code-intel is opened here, with a bounded address-space reservation."""
    return kuzu.Database(str(path), read_only=read_only, max_db_size=max_db_size())


class KuzuAdapter:
    """Persistence layer for the code knowledge graph using KuzuDB.

    Persists an in-memory KnowledgeGraph to disk via bulk_load() and provides
    Cypher query capabilities for the MCP server and web explorer.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._patched = False
        self.read_only = False
        self._db: kuzu.Database | None = None
        self._conn: kuzu.Connection | None = None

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
        """Keep the highest-confidence edge per triple, first on ties."""
        import pyarrow as pa

        best: dict[tuple[str, str, EdgeType], Edge] = {}
        dangling = 0
        for edge in edges:
            if edge.source_id not in node_ids or edge.target_id not in node_ids:
                dangling += 1
                continue
            key = (edge.source_id, edge.target_id, edge.type)
            previous = best.get(key)
            if previous is None or edge.confidence > previous.confidence:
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
        """Drop all tables and recreate the schema.

        Drops CodeRelation FIRST (FK dependency on CodeNode), then CodeNode.
        """
        conn = self._get_conn()
        conn.execute("DROP TABLE IF EXISTS CodeRelation")
        conn.execute("DROP TABLE IF EXISTS CodeNode")
        self._create_schema()

    def query(self, cypher: str, parameters: dict[str, Any] | None = None) -> list[list[Any]]:
        """Execute parameterized Cypher and return results as list of rows."""
        conn = self._get_conn()
        result = conn.execute(cypher, parameters or {})
        if isinstance(result, list):
            raise TypeError("Multiple statements not supported; pass a single Cypher query.")
        return result.get_all()

    def read_columns(self, cypher: str):
        """Export one scan without building a Python list per result row."""
        result = self._get_conn().execute(cypher)
        if isinstance(result, list):
            raise TypeError("Expected a single read query")
        with result:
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
            result = conn.execute(cypher, parameters or {})
            if isinstance(result, list):
                conn.execute("ROLLBACK")
                raise TypeError("Multiple statements not supported.")
            rows = result.get_all()
            conn.execute("COMMIT")
            return rows
        except TypeError:
            raise
        except Exception:
            conn.execute("ROLLBACK")
            raise

    def apply_delta(self, graph: KnowledgeGraph, delta: StorageDelta | None) -> None:
        """Patch a private DB copy seeded from the same normalized base as delta.

        Replacing nodes drops unchanged relationships. Restore each incident edge
        from the final graph. Plain DELETE handles changes between stable nodes.
        For broad reanalysis a bulk replacement costs less than many deletes.
        A failed write must discard staging, never publish partial results.
        """
        if self._patched:
            raise RuntimeError("Open a new private database for each revision")
        if delta is None or delta.full:
            self.drop_and_recreate()
            self.bulk_load(graph)
            return

        if delta.files_changed:
            file_count = sum(n.kind == NodeKind.FILE for n in graph.iter_nodes())
            if len(delta.files_changed) * 20 > file_count:
                self.drop_and_recreate()
                self.bulk_load(graph)
                return
        upserts = {n.id for n in delta.nodes_upsert}
        remove = upserts.union(delta.nodes_delete)
        # Kuzu 0.11.3 overcounts relationships after detaching a self-loop.
        # Broad updates are also cheaper as bulk replacements.
        if len(remove) > max(100, graph.node_count // 20) or (remove and self.query(
            "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
            "WHERE a.id IN $ids AND a.id = b.id RETURN a.id LIMIT 1", {"ids": list(remove)}
        )):
            self.drop_and_recreate()
            self.bulk_load(graph)
            return
        if not remove and not delta.edges_upsert and not delta.edges_delete:
            return
        self._patched = True
        if remove:
            # DETACH can double count edges between removed nodes, even without
            # a self-loop. Delete each relationship once before removing nodes.
            ids = {"ids": list(remove)}
            self.query(
                "MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
                "WHERE a.id IN $ids OR b.id IN $ids DELETE r", ids,
            )
            self.query("MATCH (n:CodeNode) WHERE n.id IN $ids DELETE n", ids)

        # An edge can change confidence or metadata without changing its key.
        edges = {(e.source_id, e.target_id, e.type.value): e for e in delta.edges_upsert}
        unlink = [{"src": a, "dst": b, "kind": kind}
                  for a, b, kind in set(delta.edges_delete).union(edges)
                  if a not in remove and b not in remove]
        for offset in range(0, len(unlink), _BATCH_SIZE):
            self.query(
                "UNWIND $rows AS item MATCH (a:CodeNode)-[r:CodeRelation]->(b:CodeNode) "
                "WHERE a.id = item.src AND b.id = item.dst AND r.type = item.kind DELETE r",
                {"rows": unlink[offset:offset + _BATCH_SIZE]},
            )
        if upserts:
            self._copy_nodes(list(delta.nodes_upsert))
            for edge in graph.iter_edges():
                if edge.source_id in upserts or edge.target_id in upserts:
                    key = edge.source_id, edge.target_id, edge.type.value
                    if key not in edges or edges[key].confidence < edge.confidence:
                        edges[key] = edge
        if edges:
            self._copy_edges(edges.values(), graph.node_ids())

        # The writer receives a normalized graph. Never publish a revision with
        # counters that disagree with its logical rows (Kuzu 0.11.3).
        if self.query("MATCH ()-[r:CodeRelation]->() RETURN count(r)") != [[graph.edge_count]]:
            logger.warning("Relationship count drifted during delta write. Replacing the staged tables.")
            self.drop_and_recreate()
            self.bulk_load(graph)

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
                conn.execute(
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
