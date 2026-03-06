from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import kuzu
import pandas as pd

from code_intel.constants import EdgeType
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge, Node

# Maximum rows per COPY FROM batch — avoids KuzuDB segfaults on large DataFrames.
_BATCH_SIZE = 2000


class KuzuAdapter:
    """Persistence layer for the code knowledge graph using KuzuDB.

    Persists an in-memory KnowledgeGraph to disk via bulk_load() and provides
    Cypher query capabilities for the MCP server and web explorer.
    """

    def __init__(self, db_path: str | Path) -> None:
        self._db_path = str(db_path)
        self._db: kuzu.Database | None = None
        self._conn: kuzu.Connection | None = None

    def init_db(self) -> None:
        """Initialize the database and create schema tables."""
        self._db = kuzu.Database(self._db_path)
        self._conn = kuzu.Connection(self._db)
        self._create_schema()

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

        # -- Edges (deduplicate, then batch) --
        edges = graph.edges()
        if edges:
            deduped: dict[tuple[str, str, str], Edge] = {}
            for edge in edges:
                key = (edge.source_id, edge.target_id, edge.type.value)
                existing = deduped.get(key)
                if existing is None or edge.confidence > existing.confidence:
                    deduped[key] = edge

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

    def _get_conn(self) -> kuzu.Connection:
        """Get the active connection, raising if not initialized."""
        if self._conn is None:
            raise RuntimeError("Database not initialized. Call init_db() first.")
        return self._conn
