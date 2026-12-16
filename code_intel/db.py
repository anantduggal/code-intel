from __future__ import annotations

import json
import logging
import os
import random
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

import kuzu
import pandas as pd

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, GraphDelta, Node

# Maximum rows per COPY FROM batch — avoids KuzuDB segfaults on large DataFrames.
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
        self._db: kuzu.Database | None = None
        self._conn: kuzu.Connection | None = None

    def init_db(self, read_only: bool = False) -> None:
        """Open the database. Read-write (the default) also creates the schema; servers open it ``read_only``."""
        self._db = open_database(self._db_path, read_only=read_only)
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
        """Flush a KnowledgeGraph into KuzuDB via DataFrame COPY FROM.

        Loads nodes and edges in batches of :data:`_BATCH_SIZE` to avoid
        KuzuDB segfaults on large DataFrames.  Edges are deduplicated by
        ``(source_id, target_id, type)``, keeping the highest confidence.
        """
        conn = self._get_conn()

        # -- Nodes (batched) --
        nodes = graph.nodes()
        for i in range(0, len(nodes), _BATCH_SIZE):
            node_batch = nodes[i : i + _BATCH_SIZE]
            self._load_node_batch(conn, node_batch)

        # -- Edges (deduplicate, filter dangling, then batch) --
        edges = graph.edges()
        if edges:
            # Use graph's internal dict keys for O(1) membership check
            node_ids = graph.node_ids()

            deduped: dict[tuple[str, str, str], Edge] = {}
            dangling_count = 0
            for edge in edges:
                # Skip edges with unresolved or missing targets/sources
                if edge.source_id not in node_ids or edge.target_id not in node_ids:
                    dangling_count += 1
                    continue
                key = (edge.source_id, edge.target_id, edge.type.value)
                existing = deduped.get(key)
                if existing is None or edge.confidence > existing.confidence:
                    deduped[key] = edge

            if dangling_count:
                logger.warning("Filtered %d dangling edges (unresolved/external targets)", dangling_count)

            deduped_edges = list(deduped.values())
            for i in range(0, len(deduped_edges), _BATCH_SIZE):
                edge_batch = deduped_edges[i : i + _BATCH_SIZE]
                self._load_edge_batch(conn, edge_batch)

    @staticmethod
    def _load_node_batch(conn: kuzu.Connection, batch: list[Node]) -> None:
        """COPY FROM a single batch of nodes."""
        nodes_df = pd.DataFrame(  # noqa: F841 (referenced by name in COPY FROM)
            {
                "id": [n.id for n in batch],
                "name": [n.name for n in batch],
                "kind": [n.kind.value for n in batch],
                "file_path": [n.file_path for n in batch],
                "start_line": [float(n.start_line) if n.start_line is not None else float("nan") for n in batch],
                "end_line": [float(n.end_line) if n.end_line is not None else float("nan") for n in batch],
                "docstring": [n.docstring for n in batch],
                "size_bytes": [float(n.size_bytes) if n.size_bytes is not None else float("nan") for n in batch],
                "line_count": [float(n.line_count) if n.line_count is not None else float("nan") for n in batch],
                "qualified_name": [n.qualified_name for n in batch],
                "decorators": [json.dumps(n.decorators) if n.decorators is not None else None for n in batch],
                "parameters": [n.parameters for n in batch],
                "is_async": [n.is_async for n in batch],
                "is_test": [n.is_test for n in batch],
                "source": [n.source for n in batch],
                "repo": [_derive_repo(n.id, n.kind.value, json.dumps(n.metadata) if n.metadata else None) for n in batch],
                "metadata": [json.dumps(n.metadata) if n.metadata is not None else None for n in batch],
            }
        )
        conn.execute("COPY CodeNode FROM nodes_df")

    @staticmethod
    def _load_edge_batch(conn: kuzu.Connection, batch: list[Edge]) -> None:
        """COPY FROM a single batch of edges."""
        edges_df = pd.DataFrame(  # noqa: F841 (referenced by name in COPY FROM)
            {
                "from": [e.source_id for e in batch],
                "to": [e.target_id for e in batch],
                "type": [e.type.value for e in batch],
                "confidence": [e.confidence for e in batch],
                "metadata": [json.dumps(e.metadata) for e in batch],
            }
        )
        conn.execute("COPY CodeRelation FROM edges_df")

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

    def delta_load(self, delta: GraphDelta, graph: KnowledgeGraph) -> None:
        """Apply a GraphDelta to KuzuDB via batch DELETE, COPY FROM, and UNWIND SET.

        Orchestrates 4 steps:
        1. DETACH DELETE removed nodes (cascades to connected edges)
        2. COPY FROM added nodes (reuses _load_node_batch)
        3. COPY FROM added edges (dedup + dangling filter, reuses _load_edge_batch)
        4. UNWIND SET for metadata-only modifications

        Args:
            delta: The structural diff to apply.
            graph: The new (target) graph state, used for node_ids membership checks.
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

        # Step 2: COPY FROM for added nodes (reuse _load_node_batch)
        if delta.added_nodes:
            for i in range(0, len(delta.added_nodes), _BATCH_SIZE):
                batch = delta.added_nodes[i : i + _BATCH_SIZE]
                self._load_node_batch(conn, batch)

        t2 = time.time()
        logger.info("Delta step 2 (COPY FROM %d nodes): %.1fs", len(delta.added_nodes), t2 - t1)

        # Step 3: COPY FROM for added edges (dedup + dangling filter, then _load_edge_batch)
        # Use KuzuDB's actual node IDs for dangling filter, not in-memory graph.
        # The in-memory graph may contain nodes that were never persisted to KuzuDB
        # (e.g., Folder nodes from walk_repo that were filtered during incremental re-walk).
        deduped_edges: list[Edge] = []
        if delta.added_edges:
            kuzu_node_ids: set[str] = set()
            t_q = time.time()
            result = conn.execute("MATCH (n:CodeNode) RETURN n.id")
            for row in result.get_all():
                kuzu_node_ids.add(row[0])
            logger.info("Delta step 3a (KuzuDB node ID query, %d nodes): %.1fs", len(kuzu_node_ids), time.time() - t_q)

            graph_node_ids = graph.node_ids()
            dangling_count = 0
            deduped: dict[tuple[str, str, str], Edge] = {}
            for edge in delta.added_edges:
                if edge.source_id not in kuzu_node_ids or edge.target_id not in kuzu_node_ids:
                    dangling_count += 1
                    # Log details for first few dangling edges to aid debugging
                    if dangling_count <= 5:
                        in_graph_src = edge.source_id in graph_node_ids
                        in_graph_tgt = edge.target_id in graph_node_ids
                        in_kuzu_src = edge.source_id in kuzu_node_ids
                        in_kuzu_tgt = edge.target_id in kuzu_node_ids
                        logger.warning(
                            "Delta dangling edge: %s -> %s (%s) | "
                            "src in_graph=%s in_kuzu=%s | tgt in_graph=%s in_kuzu=%s",
                            edge.source_id[:60],
                            edge.target_id[:60],
                            edge.type.value,
                            in_graph_src,
                            in_kuzu_src,
                            in_graph_tgt,
                            in_kuzu_tgt,
                        )
                    continue
                key = (edge.source_id, edge.target_id, edge.type.value)
                existing = deduped.get(key)
                if existing is None or edge.confidence > existing.confidence:
                    deduped[key] = edge

            if dangling_count:
                logger.warning("Delta: filtered %d dangling edges (in-memory but not in KuzuDB)", dangling_count)

            deduped_edges = list(deduped.values())
            for i in range(0, len(deduped_edges), _BATCH_SIZE):
                batch = deduped_edges[i : i + _BATCH_SIZE]
                self._load_edge_batch(conn, batch)

        t3 = time.time()
        logger.info("Delta step 3 (COPY FROM %d edges, %d dangling filtered): %.1fs", len(deduped_edges), dangling_count if delta.added_edges else 0, t3 - t2)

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
            len(deduped_edges),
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
