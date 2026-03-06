"""FastMCP HTTP transport wrapper for the code-intelligence MCP server.

Provides ``create_serve_app(db_path)`` which returns a FastAPI application with:
- CORS middleware (for ngrok / browser consumers)
- ``/health`` endpoint
- FastMCP streamable-HTTP transport mounted at ``/``

Tools are wired in via ``register_tools(mcp, adapter, ...)``.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.mcp.resources import register_resources
from code_intel.mcp.staleness import check_staleness, format_staleness_header
from code_intel.mcp.tools.context import format_context
from code_intel.mcp.tools.coupling import format_coupling
from code_intel.mcp.tools.cypher import format_cypher
from code_intel.mcp.tools.dead_code import format_dead_code
from code_intel.mcp.tools.detect_changes import format_detect_changes
from code_intel.mcp.tools.feature_context import register_feature_context_tool
from code_intel.mcp.tools.impact import format_impact
from code_intel.mcp.tools.link_doc import register_link_doc_tool
from code_intel.mcp.tools.list_features import register_list_features_tool
from code_intel.mcp.tools.query import format_query_results
from code_intel.mcp.tools.query_feature import register_query_feature_tool
from code_intel.mcp.tools.query_intent import register_query_intent_tool
from search.bm25 import BM25Index
from search.hybrid import SearchResult

logger = logging.getLogger(__name__)

_MCP_NAME = "code-intel"
_MCP_INSTRUCTIONS = (
    "Code Intelligence Graph MCP Server. "
    "Tools: query (search symbols by name/concept), "
    "context (360-degree view of a symbol's relationships), "
    "impact (blast radius analysis for change planning), "
    "detect_changes (map git diff to graph symbols), "
    "dead_code (find unreachable symbols), "
    "coupling (show co-change file pairs), "
    "cypher (run read-only Cypher queries), "
    "query_intent (search developer intent: commit messages, PRs, comments), "
    "link_doc (link design documents to code symbols), "
    "query_feature (search feature docs), "
    "list_features (browse feature catalog), "
    "feature_context (read full feature doc). "
    "Resources: repo://schema (graph schema reference), "
    "repo://communities (detected communities), "
    "repo://processes (detected processes), "
    "repo://staleness (index freshness), "
    "repo://context (repository overview)."
)


def register_tools(
    mcp: FastMCP,
    adapter: KuzuAdapter,
    repo_path: str | None = None,
    db_path: Path | None = None,
) -> None:
    """Register MCP tools against the FastMCP instance.

    Args:
        mcp: The FastMCP server instance to register tools on.
        adapter: KuzuAdapter for Cypher graph queries.
        repo_path: Path to the git repository root (for staleness detection).
        db_path: Path to the KuzuDB database directory (for index loading).
    """
    # -- Compute staleness once (cached as closure variable) --
    staleness_header = ""
    if repo_path and db_path:
        is_stale, commits_behind = check_staleness(repo_path, db_path)
        staleness_header = format_staleness_header(is_stale, commits_behind)

    # -- Load BM25 index (graceful degradation if not found) --
    bm25_index: BM25Index | None = None
    if db_path:
        bm25_path = db_path.parent / "bm25_index.json"
        if bm25_path.exists():
            try:
                bm25_index = BM25Index.load(bm25_path)
                logger.info("Loaded BM25 index from %s", bm25_path)
            except Exception:
                logger.warning("Failed to load BM25 index from %s", bm25_path, exc_info=True)
        else:
            logger.warning("BM25 index not found at %s -- query tool will be unavailable", bm25_path)

    # -- Load text representations for snippets --
    text_reprs: dict[str, str] = {}
    if db_path:
        text_repr_path = db_path.parent / "text_representations.json"
        if text_repr_path.exists():
            try:
                with open(text_repr_path) as f:
                    text_reprs = json.load(f)
                logger.info("Loaded %d text representations", len(text_reprs))
            except Exception:
                logger.warning("Failed to load text representations", exc_info=True)

    @mcp.tool()
    async def query(query: str, top_k: int = 10) -> str:
        """Search the codebase by name, path, docstring, or concept.

        Returns process-grouped results with symbol signatures and file locations.
        """
        if bm25_index is None:
            return staleness_header + "Search index not available. Run the build pipeline first to create the index."

        # BM25 search
        raw_results = bm25_index.search(query, top_k=top_k)
        results = [
            SearchResult(
                node_id=doc_id,
                score=score,
                bm25_rank=rank + 1,
                semantic_rank=None,
                text_snippet=text_reprs.get(doc_id, "")[:200],
            )
            for rank, (doc_id, score) in enumerate(raw_results)
        ]

        # Optional process grouping via Cypher
        process_groups = _build_process_groups(results, adapter)

        return format_query_results(results, process_groups, staleness_header)

    @mcp.tool()
    async def context(symbol_id: str) -> str:
        """Get 360-degree view of a symbol: callers, callees, processes, community, types, heritage."""
        return format_context(symbol_id, adapter, staleness_header)

    @mcp.tool()
    async def impact(symbol_id: str, max_depth: int = 3) -> str:
        """Analyze blast radius: who breaks if this symbol changes."""
        return format_impact(symbol_id, adapter, max_depth, staleness_header)

    @mcp.tool()
    async def detect_changes(ref: str | None = None) -> str:
        """Map git diff to graph nodes: see which symbols changed."""
        return format_detect_changes(adapter, repo_path or "", ref, staleness_header)

    @mcp.tool()
    async def dead_code(path: str | None = None) -> str:
        """Find unreachable symbols with exemption reasoning."""
        return format_dead_code(adapter, path, staleness_header)

    @mcp.tool()
    async def coupling(file_path: str) -> str:
        """Show files that historically change together with the given file."""
        return format_coupling(adapter, file_path, staleness_header)

    _cypher_schema = (
        "Schema: CodeNode(id, name, kind, file_path, start_line, end_line, docstring, metadata)\n"
        "Edge: CodeRelation(type, confidence, metadata) FROM CodeNode TO CodeNode\n"
        f"Node kinds: {', '.join(k.value for k in NodeKind)}\n"
        f"Edge types: {', '.join(e.value for e in EdgeType)}"
    )

    @mcp.tool()
    async def cypher(query: str) -> str:
        f"""Execute a read-only Cypher query against the knowledge graph.

        {_cypher_schema}
        """
        return format_cypher(adapter, query, staleness_header)

    # -- Register intent tools (graceful degradation if Pinecone key missing) --
    pinecone_key = os.getenv("PINECONE_API_KEY")
    if pinecone_key:
        try:
            from code_intel.intent.store import IntentStore

            intent_store = IntentStore(api_key=pinecone_key)
            register_query_intent_tool(mcp, intent_store)
            register_link_doc_tool(mcp, intent_store)
            logger.info("Registered intent tools (query_intent, link_doc)")
        except Exception:
            logger.warning("Failed to initialize intent tools -- skipping", exc_info=True)
    else:
        logger.info("PINECONE_API_KEY not set -- intent tools (query_intent, link_doc) not registered")

    # -- Register feature query tools (list + context always; query_feature needs Pinecone) --
    docs_dir = Path("docs/features")
    register_list_features_tool(mcp, docs_dir)
    register_feature_context_tool(mcp, docs_dir)

    if pinecone_key:
        try:
            from code_intel.synthesis.store import FeatureStore

            feature_store = FeatureStore(api_key=pinecone_key)
            register_query_feature_tool(mcp, feature_store)
            logger.info("Registered feature query tool (query_feature)")
        except Exception:
            logger.warning("Failed to initialize feature store -- query_feature skipped", exc_info=True)

    # -- Register resources --
    register_resources(mcp, adapter, repo_path or "", db_path)


def _build_process_groups(
    results: list[SearchResult],
    adapter: KuzuAdapter,
) -> dict[str, list[SearchResult]] | None:
    """Group results by process using STEP_IN_PROCESS edges in the graph.

    Returns None if no results have process associations.
    """
    if not results:
        return None

    node_ids = [r.node_id for r in results]
    result_map = {r.node_id: r for r in results}

    # Query STEP_IN_PROCESS edges for all result node_ids
    try:
        rows = adapter.query(
            "MATCH (sym:CodeNode)-[r:CodeRelation]->(proc:CodeNode) "
            "WHERE r.type = 'STEP_IN_PROCESS' AND sym.id IN $node_ids "
            "RETURN sym.id, proc.name",
            {"node_ids": node_ids},
        )
    except Exception:
        logger.warning("Process grouping query failed", exc_info=True)
        return None

    if not rows:
        return None

    # Build groups
    symbol_processes: dict[str, list[str]] = {}
    for row in rows:
        sym_id, proc_name = row[0], row[1]
        symbol_processes.setdefault(sym_id, []).append(proc_name)

    groups: dict[str, list[SearchResult]] = {}
    grouped_ids: set[str] = set()

    for sym_id, proc_names in symbol_processes.items():
        if sym_id in result_map:
            grouped_ids.add(sym_id)
            for pname in proc_names:
                groups.setdefault(pname, []).append(result_map[sym_id])

    # Ungrouped results
    ungrouped = [r for r in results if r.node_id not in grouped_ids]
    if ungrouped:
        groups["_ungrouped"] = ungrouped

    return groups if groups else None


def create_mcp_server(db_path: Path, verbose: bool = False) -> FastMCP:
    """Create and configure the FastMCP server with registered tools.

    Args:
        db_path: Path to the KuzuDB database directory.
        verbose: Enable verbose logging when True.

    Returns:
        A configured FastMCP instance with tools registered.
    """
    if verbose:
        logging.basicConfig(level=logging.DEBUG)

    adapter = KuzuAdapter(db_path)
    adapter.init_db()

    # Derive repo_path from db_path: .code-intel/graph.db -> parent of .code-intel
    repo_path = str(db_path.parent.parent)

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=False,
    )
    mcp = FastMCP(name=_MCP_NAME, instructions=_MCP_INSTRUCTIONS, stateless_http=True, transport_security=transport_security)
    register_tools(mcp, adapter, repo_path=repo_path, db_path=db_path)
    return mcp


def create_serve_app(db_path: Path, verbose: bool = False) -> FastAPI:
    """Create the full FastAPI application wrapping the MCP server.

    Args:
        db_path: Path to the KuzuDB database directory.
        verbose: Enable verbose logging when True.

    Returns:
        A FastAPI app with CORS, /health, and MCP transport mounted at /.
    """
    mcp = create_mcp_server(db_path, verbose)

    # CRITICAL: streamable_http_app() must be called BEFORE the lifespan
    # because session_manager is lazy-initialized here.
    mcp_starlette = mcp.streamable_http_app()

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="code-intel MCP", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "db": str(db_path)}

    # REST bridge for the frontend explorer — translates JSON-RPC tool calls
    # into direct adapter calls so the frontend doesn't need MCP session setup.
    from code_intel.db import KuzuAdapter as _KA

    _adapter = _KA(db_path)
    _adapter.init_db()

    _bm25_path = db_path.parent / "bm25_index.json"
    _bm25 = BM25Index.load(_bm25_path) if _bm25_path.exists() else None

    _text_repr_path = db_path.parent / "text_representations.json"
    _text_reprs: dict[str, str] = {}
    if _text_repr_path.exists():
        with open(_text_repr_path) as _f:
            _text_reprs = json.load(_f)

    @app.post("/api/mcp")
    async def api_mcp_bridge(req: dict[str, Any]) -> dict[str, Any]:
        body = req
        method = body.get("method", "")
        params = body.get("params", {})
        req_id = body.get("id", 0)

        if method != "tools/call":
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Unsupported method: {method}"}}

        tool_name = params.get("name", "")
        tool_args = params.get("arguments", {})

        def _query_as_dicts(cypher: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
            conn = _adapter._get_conn()
            result = conn.execute(cypher, params or {})
            columns = result.get_column_names()
            return [dict(zip(columns, row)) for row in result.get_all()]

        try:
            if tool_name == "cypher":
                query_str = tool_args.get("query", "")
                if "LIMIT" not in query_str.upper():
                    query_str += " LIMIT 500"
                rows = _query_as_dicts(query_str)
                content = [{"type": "text", "text": json.dumps(rows, default=str)}]
            elif tool_name == "query":
                if _bm25 is None:
                    content = [{"type": "text", "text": "Search index not available."}]
                else:
                    raw = _bm25.search(tool_args.get("query", ""), top_k=tool_args.get("top_k", 10))
                    results = [{"node_id": doc_id, "score": score, "snippet": _text_reprs.get(doc_id, "")[:200]} for doc_id, score in raw]
                    content = [{"type": "text", "text": json.dumps(results, default=str)}]
            elif tool_name == "context":
                symbol_id = tool_args.get("symbol_id", "")
                rows = _query_as_dicts(
                    "MATCH (n:CodeNode) WHERE n.id = $id "
                    "OPTIONAL MATCH (n)-[r:CodeRelation]->(m:CodeNode) "
                    "RETURN n.id, n.name, n.kind, n.file_path, n.start_line, n.end_line, n.docstring, "
                    "r.type, m.id, m.name, m.kind, m.file_path",
                    {"id": symbol_id},
                )
                content = [{"type": "text", "text": json.dumps(rows, default=str)}]
            elif tool_name == "dead_code":
                top_k = tool_args.get("top_k", 50)
                rows = _query_as_dicts(
                    "MATCH (n:CodeNode) WHERE n.metadata CONTAINS 'dead_reason' "
                    f"RETURN n.id, n.name, n.kind, n.file_path, n.metadata LIMIT {int(top_k)}"
                )
                content = [{"type": "text", "text": json.dumps(rows, default=str)}]
            else:
                content = [{"type": "text", "text": f"Unknown tool: {tool_name}"}]

            return {"jsonrpc": "2.0", "id": req_id, "result": {"content": content}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": str(exc)}}

    static_dir = Path(__file__).parent / "static"
    if static_dir.exists():
        from starlette.staticfiles import StaticFiles

        app.mount("/explorer", StaticFiles(directory=str(static_dir), html=True), name="explorer")

    app.mount("/", mcp_starlette)
    return app
