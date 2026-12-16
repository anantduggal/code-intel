"""FastMCP HTTP transport wrapper for the code-intelligence MCP server.

Provides ``create_serve_app(db_path)`` which returns a FastAPI application with:
- CORS middleware (for ngrok / browser consumers)
- ``/health`` endpoint
- FastMCP streamable-HTTP transport mounted at ``/``

Tools are wired in via ``register_tools(mcp, adapter, ...)``.
"""

from __future__ import annotations

import contextlib
import hmac
import inspect
import json
import logging
import os
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from code_intel.constants import EdgeType, NodeKind
from code_intel.db import KuzuAdapter
from code_intel.extras import MissingExtraError, has_module
from code_intel.mcp.resources import register_resources
from code_intel.mcp.staleness import check_staleness, format_staleness_header
from code_intel.mcp.tools.context import format_context
from code_intel.mcp.tools.coupling import format_coupling
from code_intel.mcp.tools.cypher import _inject_limit, format_cypher, validate_read_query
from code_intel.mcp.tools.dead_code import format_dead_code
from code_intel.mcp.tools.detect_changes import format_detect_changes
from code_intel.mcp.tools.diff_impact import format_diff_impact
from code_intel.mcp.tools.feature_context import register_feature_context_tool
from code_intel.mcp.tools.api_surface import register_api_surface_tool
from code_intel.mcp.tools.feature_flag import register_feature_flag_tool
from code_intel.mcp.tools.impact import format_impact
from code_intel.mcp.tools.link_doc import register_link_doc_tool
from code_intel.mcp.tools.list_features import register_list_features_tool
from code_intel.mcp.tools.query import format_query_results
from code_intel.mcp.tools.query_feature import register_query_feature_tool
from code_intel.mcp.tools.query_intent import register_query_intent_tool
from search.bm25 import BM25Index
from search.embeddings import EmbeddingIndex, _init_genai_client, make_cached_embed_query
from search.build import BODY_INDEX_FILE, load_source_roots
from search.engine import SearchEngine, load_search_engine
from search.hybrid import SearchResult
from search.literal import LiteralIndex
from search.symbols import load_symbol_index

logger = logging.getLogger(__name__)

_MCP_NAME = "code-intel"

#: Names the HTTP server answers to by default: loopback only (DNS-rebinding protection).
LOOPBACK_HOSTS: tuple[str, ...] = ("127.0.0.1", "localhost", "[::1]")
LOOPBACK_HOST_HEADERS: tuple[str, ...] = tuple(h for n in LOOPBACK_HOSTS for h in (n, f"{n}:*"))
LOOPBACK_ORIGINS: tuple[str, ...] = tuple(o for n in LOOPBACK_HOSTS for o in (f"http://{n}", f"http://{n}:*"))
#: Bind addresses that are not a name a client would send in its Host header.
WILDCARD_HOSTS: frozenset[str] = frozenset({"0.0.0.0", "::", ""})
# Tools backed by the optional 'intent' extra (vector store); listed only when they are registered.
_INTENT_TOOLS_TEXT = (
    "query_intent (search developer intent: commit messages, PRs, comments), "
    "link_doc (link design documents to code symbols), "
    "query_feature (search feature docs), "
)
_MCP_INSTRUCTIONS_HEAD = (
    "Code Intelligence Graph MCP Server. "
    "Tools: query (search symbols by name/concept), "
    "context (360-degree view of a symbol's relationships), "
    "impact (blast radius analysis for change planning), "
    "detect_changes (map git diff to graph symbols), "
    "diff_impact (blast radius for all changed symbols in a diff), "
    "dead_code (find unreachable symbols), "
    "coupling (show co-change file pairs), "
    "cypher (run read-only Cypher queries), "
)
_MCP_INSTRUCTIONS_TAIL = (
    "list_features (browse feature catalog), "
    "feature_context (read full feature doc), "
    "feature_flag (trace a feature flag across FE+BE: gated components, behaviors, dead signals), "
    "api_surface (FE-BE endpoint mapping: callers, handlers, orphans for a path or module). "
    "All tools (except cypher) accept a `scope` parameter: "
    "'fe' (Frontend TypeScript only), 'be' (backend Python only), "
    "'cross' (shared feature flags only), or null (all repos, results partitioned by repo). "
    "The cypher tool does not apply scope filtering -- use WHERE n.repo = 'fe' in your query if needed. "
    "Resources: repo://schema (graph schema reference), "
    "repo://communities (detected communities), "
    "repo://processes (detected processes), "
    "repo://staleness (index freshness), "
    "repo://context (repository overview)."
)


def _mcp_instructions(intent_tools: bool = False) -> str:
    """Server instructions listing only the tools that will be registered."""
    return _MCP_INSTRUCTIONS_HEAD + (_INTENT_TOOLS_TEXT if intent_tools else "") + _MCP_INSTRUCTIONS_TAIL


_MCP_INSTRUCTIONS = _mcp_instructions(intent_tools=False)


def _intent_tools_status() -> tuple[bool, str]:
    """Whether the vector-store tools (query_intent, link_doc, query_feature) can be registered, and why not."""
    if not os.getenv("PINECONE_API_KEY"):
        return False, "PINECONE_API_KEY not set"
    if not has_module("pinecone"):
        return False, "the optional 'intent' extra is not installed (pip install 'code-intel[intent]')"
    return True, ""


_HYBRID_FALLBACK_WARNING = (
    "Warning: Hybrid unavailable (embeddings not configured) -- BM25 only. "
    "For hybrid search, install code-intel[embeddings] and set GCP_CREDENTIALS_JSON.\n\n"
)

_VALID_MODES = {"hybrid", "bm25", "semantic"}


def _resolve_search_mode(
    mode: str,
    embeddings_available: bool,
) -> tuple[str, bool, str | None]:
    """Resolve the effective search mode given embedding availability.

    Returns:
        (effective_mode, fallback, error_message_or_none)
    """
    if mode not in _VALID_MODES:
        return mode, False, f"Invalid search mode: {mode!r}. Must be 'hybrid', 'bm25', or 'semantic'."

    if mode in ("hybrid", "semantic") and not embeddings_available:
        if mode == "semantic":
            return mode, False, "Semantic search unavailable (embeddings not configured). Use mode='hybrid' or mode='bm25'."
        # hybrid -> fall back to bm25
        return "bm25", True, None

    return mode, False, None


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

    # -- Load embedding index (graceful degradation if not found) --
    embedding_index: EmbeddingIndex | None = None
    if db_path:
        emb_path = db_path.parent / "embedding_index"
        if Path(f"{emb_path}.npy").exists() and Path(f"{emb_path}_doc_ids.json").exists():
            try:
                embedding_index = EmbeddingIndex.load(emb_path)
                logger.info("Loaded embedding index from %s", emb_path)
            except Exception:
                logger.warning("Failed to load embedding index", exc_info=True)

    # -- Init Gemini client (only if embedding index loaded) --
    genai_client = None
    cached_embed = None
    if embedding_index is not None:
        try:
            genai_client = _init_genai_client()
            cached_embed = make_cached_embed_query(genai_client)
            logger.info("Initialized Gemini client for hybrid search")
        except MissingExtraError as exc:
            logger.info("Hybrid/semantic search unavailable: %s", exc)
            embedding_index = None
        except Exception:
            logger.warning("Failed to init Gemini client -- hybrid/semantic search unavailable", exc_info=True)
            embedding_index = None  # Can't use embeddings without client

    # -- One search engine: exact-name pinning + BM25 (+ semantic when embeddings are available) --
    embeddings_available = embedding_index is not None and genai_client is not None
    search_engine: SearchEngine | None = None
    if bm25_index is not None:
        semantic = None
        if embeddings_available and embedding_index is not None and cached_embed is not None:
            _emb_index, _embed = embedding_index, cached_embed

            def semantic(q: str, k: int) -> list[tuple[str, float]]:
                return _emb_index.search(_embed(q), top_k=k)

        body_index: BM25Index | None = None
        body_path = db_path.parent / BODY_INDEX_FILE if db_path else None
        if body_path is not None and body_path.exists():
            try:
                body_index = BM25Index.load(body_path)
            except Exception:
                logger.warning("Failed to load body index from %s", body_path, exc_info=True)
        symbols = load_symbol_index(db_path.parent) if db_path else None
        roots = load_source_roots(db_path.parent, repo_path) if db_path else {}
        search_engine = SearchEngine(
            meta=bm25_index,
            text_reprs=text_reprs,
            symbols=symbols,
            semantic=semantic,
            body=body_index,
            literal=LiteralIndex(symbols, roots) if symbols is not None and roots else None,
        )
        logger.info("Search engine ready (%s)", "BM25 + semantic" if semantic else "BM25 only")

    @mcp.tool()
    async def query(
        query: str,
        top_k: int = 10,
        mode: str = "hybrid",
        scope: str | None = None,
        include_hints: bool = True,
        include: list[str] | None = None,
        kinds: list[str] | None = None,
        include_tests: bool = True,
    ) -> str:
        """Search the codebase by name, path, docstring, source text, or concept.

        Args:
            query: Natural language or symbol name (e.g. "authentication", "handle_upload").
            top_k: Max results (default 10).
            mode: Search mode -- "hybrid" (BM25 + semantic, default), "bm25" (exact matching),
                or "semantic" (conceptual similarity). Falls back to BM25 if embeddings unavailable.
            scope: Repo filter -- "fe" (Frontend TypeScript), "be" (backend Python),
                "cross" (shared feature flags), or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.
            include: Sections to expand. Default compact numbered list.
                Use ["all"] for full output, or selective tags: snippets, process_groups, rank_detail.
            kinds: Keep only these node kinds, e.g. ["Class"] or ["Function", "Method"].
            include_tests: Set false to leave test code out.

        An exact symbol name ranks that symbol first; a pasted string (error message, log line) finds the code
        that contains it.

        Output: Numbered results with symbol ID, kind, file:line, score. Process-grouped when available.

        Related: context (details for a result) | impact (blast radius) | dead_code (unreachable symbols)
        """
        if bm25_index is None:
            return staleness_header + "Search index not available. Run the build pipeline first to create the index."

        # Resolve effective mode with fallback
        effective_mode, fallback, error = _resolve_search_mode(mode, embeddings_available)
        if error is not None:
            return staleness_header + error

        assert search_engine is not None
        try:
            results = search_engine.search(
                query,
                top_k=top_k,
                mode=effective_mode,
                include_tests=include_tests,
                kinds=kinds,
                scope=scope if search_engine.can_filter else None,
            )
        except ValueError as exc:
            return staleness_header + str(exc)

        # Optional process grouping via Cypher
        process_groups = _build_process_groups(results, adapter)

        # Build warning prefix if fallback
        warning = _HYBRID_FALLBACK_WARNING if fallback else ""

        return warning + format_query_results(
            results, process_groups, staleness_header + search_engine.notice,
            include_hints=include_hints, include=include,
            mode=effective_mode, fallback=fallback, scope=scope, prefiltered=search_engine.can_filter, query=query,
        )

    @mcp.tool()
    async def context(
        symbol_id: str, scope: str | None = None, include_hints: bool = True, include: list[str] | None = None
    ) -> str:
        """Get 360-degree view of a symbol: callers, callees, processes, community, types, heritage.

        Args:
            symbol_id: Composite ID "file_path:name:KIND" (e.g. "app/auth.py:login:Function").
                Use query tool first to find valid symbol IDs.
            scope: Repo filter -- "fe" (Frontend TypeScript), "be" (backend Python),
                "cross" (shared feature flags), or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.
            include: Sections to expand. Default compact overview with counts.
                Use ["all"] for full output, or selective tags: callers, callees, processes, community, heritage, types.

        Output: Identity + counts per section (callers, callees, processes, community, heritage, types).

        Related: query (find IDs) | impact (blast radius) | coupling (co-change files)
        """
        return format_context(
            symbol_id, adapter, staleness_header, include_hints=include_hints, include=include, scope=scope
        )

    @mcp.tool()
    async def impact(
        symbol_id: str,
        max_depth: int = 3,
        scope: str | None = None,
        include_hints: bool = True,
        include: list[str] | None = None,
    ) -> str:
        """Analyze blast radius: who breaks if this symbol changes.

        Args:
            symbol_id: Composite ID "file_path:name:KIND" (e.g. "app/auth.py:login:Function").
            max_depth: BFS traversal depth (default 3).
            scope: Repo filter -- "fe" (Frontend TypeScript), "be" (backend Python),
                "cross" (shared feature flags), or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.
            include: Sections to expand. Default compact summary with tier counts.
                Use ["all"] for full output, or selective tags: will_break, likely_affected, may_need_testing, processes.

        Output: Total affected, tier counts (WILL BREAK, LIKELY AFFECTED, MAY NEED TESTING), impacted process names.

        Related: context (symbol details) | detect_changes (find changed symbols) | coupling (co-change files)
        """
        return format_impact(
            symbol_id, adapter, max_depth, staleness_header, include_hints=include_hints, include=include, scope=scope
        )

    @mcp.tool()
    async def detect_changes(
        ref: str | None = None, scope: str | None = None, include_hints: bool = True
    ) -> str:
        """Map git diff to graph symbols: see which functions/classes changed.

        Args:
            ref: Git ref to diff against (e.g. "HEAD~3", "main..HEAD"). Default: working tree vs HEAD.
            scope: Repo filter -- "fe" (Frontend TypeScript), "be" (backend Python),
                "cross" (shared feature flags), or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.

        Output: Changed symbols grouped by file, plus unmapped files list.

        Related: impact (blast radius for changed symbol) | context (details) | coupling (co-change files)
        """
        return format_detect_changes(
            adapter, repo_path or "", ref, staleness_header, include_hints=include_hints, scope=scope
        )

    @mcp.tool()
    async def diff_impact(
        ref: str | None = None,
        max_depth: int = 3,
        scope: str | None = None,
        include_hints: bool = True,
        include: list[str] | None = None,
    ) -> str:
        """Blast radius for all changed symbols in a diff -- one call, full picture.

        Args:
            ref: Git ref to diff against (e.g. "HEAD~3", "main..HEAD"). Default: working tree vs HEAD.
            max_depth: BFS traversal depth (default 3).
            scope: Repo filter -- "fe" (Frontend TypeScript), "be" (backend Python),
                "cross" (shared feature flags), or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.
            include: Sections to expand. Default compact merged tier counts.
                Use ["all"] for full output, or selective tags: summary, per_symbol, processes.

        Output: Merged blast radius (deduplicated union) + per-symbol tier breakdowns.

        Related: detect_changes (list changed symbols) | impact (single symbol blast radius) | context (symbol details)
        """
        return format_diff_impact(
            adapter, repo_path or "", ref, max_depth,
            staleness_header, include_hints=include_hints, include=include, scope=scope,
        )

    @mcp.tool()
    async def dead_code(
        path: str | None = None, scope: str | None = None, include_hints: bool = True, include: list[str] | None = None
    ) -> str:
        """Find unreachable symbols: confirmed dead and possibly dead with exemption reasoning.

        Args:
            path: File path prefix to scope analysis (e.g. "app/api/"). Default: entire codebase.
            scope: Repo filter -- "fe" (Frontend TypeScript), "be" (backend Python),
                "cross" (shared feature flags), or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.
            include: Sections to expand. Default compact counts.
                Use ["all"] for full output, or selective tags: confirmed, possibly_dead.

        Output: Confirmed and possibly dead symbol lists with file locations and reasons.

        Related: context (verify if truly unreachable) | query (search for usages) | impact (check dependents)
        """
        return format_dead_code(
            adapter, path, staleness_header, include_hints=include_hints, include=include, scope=scope
        )

    @mcp.tool()
    async def coupling(file_path: str, scope: str | None = None, include_hints: bool = True) -> str:
        """Show files that historically change together with the given file.

        Args:
            file_path: File to analyze (e.g. "app/api/auth.py").
            scope: Repo filter -- "fe" (Frontend TypeScript), "be" (backend Python),
                "cross" (shared feature flags), or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.

        Output: Table of coupled files with Jaccard scores, co-change counts, recent commits.

        Related: detect_changes (find recently changed files) | impact (blast radius) | context (symbol details)
        """
        return format_coupling(adapter, file_path, staleness_header, include_hints=include_hints, scope=scope)

    _cypher_schema = (
        "Schema: CodeNode(id, name, kind, file_path, start_line, end_line, docstring, repo, metadata)\n"
        "Edge: CodeRelation(type, confidence, metadata) FROM CodeNode TO CodeNode\n"
        f"Node kinds: {', '.join(k.value for k in NodeKind)}\n"
        f"Edge types: {', '.join(e.value for e in EdgeType)}"
    )

    async def cypher(query: str, include_hints: bool = True) -> str:
        """Execute a read-only Cypher query against the knowledge graph.

        Args:
            query: Cypher MATCH/RETURN statement (e.g. "MATCH (n:CodeNode) WHERE n.name = 'login' RETURN n.id, n.kind").
                Write-keywords (CREATE, DELETE, SET, etc.) are rejected. LIMIT auto-injected if missing (default 100, max 1000).
            include_hints: Set false to suppress Next Steps section.

        Output: Markdown table of query results.

        Related: context (structured symbol view) | query (text search) | schema resource (repo://schema)
        """
        return format_cypher(adapter, query, staleness_header, include_hints=include_hints)

    # A docstring cannot be an f-string (it would be None), so the schema is appended here.
    mcp.add_tool(cypher, name="cypher", description=inspect.cleandoc(cypher.__doc__ or "") + "\n\n" + _cypher_schema)

    # -- Register intent tools (graceful degradation if the key or the 'intent' extra is missing) --
    intent_tools, intent_reason = _intent_tools_status()
    pinecone_key = os.getenv("PINECONE_API_KEY")
    if intent_tools:
        try:
            from code_intel.intent.store import IntentStore

            intent_store = IntentStore(api_key=pinecone_key)
            register_query_intent_tool(mcp, intent_store)
            register_link_doc_tool(mcp, intent_store)
            logger.info("Registered intent tools (query_intent, link_doc)")
        except Exception:
            logger.warning("Failed to initialize intent tools -- skipping", exc_info=True)
    else:
        logger.info("%s -- intent tools (query_intent, link_doc, query_feature) not registered", intent_reason)

    # -- Register feature query tools (list + context always; query_feature needs Pinecone) --
    docs_dir = Path("docs/features")
    register_list_features_tool(mcp, docs_dir)
    register_feature_context_tool(mcp, docs_dir)
    register_feature_flag_tool(mcp, adapter, staleness_header)
    register_api_surface_tool(mcp, adapter, staleness_header)

    if intent_tools:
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


def create_mcp_server(
    db_path: Path,
    verbose: bool = False,
    adapter: KuzuAdapter | None = None,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
) -> FastMCP:
    """Create and configure the FastMCP server with registered tools.

    Args:
        db_path: Path to the KuzuDB database directory.
        verbose: Enable verbose logging when True.
        adapter: An open adapter to share; by default the database is opened read-only here.
        allowed_hosts: Host headers the HTTP transport accepts (DNS-rebinding protection); default loopback only.
        allowed_origins: Origin headers it accepts; default loopback only.

    Returns:
        A configured FastMCP instance with tools registered.
    """
    if verbose:
        logging.basicConfig(level=logging.DEBUG)

    if adapter is None:
        adapter = KuzuAdapter(db_path)
        adapter.init_db(read_only=True)

    # Derive repo_path from db_path: .code-intel/graph.db -> parent of .code-intel
    repo_path = str(db_path.parent.parent)

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts if allowed_hosts is not None else list(LOOPBACK_HOST_HEADERS),
        allowed_origins=allowed_origins if allowed_origins is not None else list(LOOPBACK_ORIGINS),
    )
    mcp = FastMCP(name=_MCP_NAME, instructions=_mcp_instructions(intent_tools=_intent_tools_status()[0]), stateless_http=True, transport_security=transport_security)
    register_tools(mcp, adapter, repo_path=repo_path, db_path=db_path)
    return mcp


def create_serve_app(
    db_path: Path,
    verbose: bool = False,
    host: str = "127.0.0.1",
    allowed_hosts: tuple[str, ...] = (),
    cors_origins: tuple[str, ...] = (),
    token: str | None = None,
) -> FastAPI:
    """Create the full FastAPI application wrapping the MCP server.

    Secure by default: the database is opened read-only; requests must carry a loopback Host header (plus ``host``
    and ``allowed_hosts`` when given), which blocks DNS rebinding; CORS is off unless ``cors_origins`` are given;
    and with ``token`` every request needs ``Authorization: Bearer <token>``.

    Args:
        db_path: Path to the KuzuDB database directory.
        verbose: Enable verbose logging when True.
        host: The address the server binds (added to the accepted Host headers unless it is a wildcard).
        allowed_hosts: Further Host header names to accept (e.g. a public hostname in front of the server).
        cors_origins: Browser origins allowed to call the server (none by default).
        token: Shared secret required as a bearer token on every request.

    Returns:
        A FastAPI app with /health, the /api/mcp bridge, and the MCP transport mounted at /.
    """
    names = sorted(set(LOOPBACK_HOSTS) | set(allowed_hosts) | ({host} if host not in WILDCARD_HOSTS else set()))
    adapter = KuzuAdapter(db_path)
    adapter.init_db(read_only=True)
    mcp = create_mcp_server(
        db_path,
        verbose,
        adapter=adapter,
        allowed_hosts=[h for n in names for h in (n, f"{n}:*")],
        allowed_origins=list(LOOPBACK_ORIGINS) + list(cors_origins),
    )

    # CRITICAL: streamable_http_app() must be called BEFORE the lifespan
    # because session_manager is lazy-initialized here.
    mcp_starlette = mcp.streamable_http_app()

    @contextlib.asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        async with mcp.session_manager.run():
            yield

    app = FastAPI(title="code-intel MCP", lifespan=lifespan)
    if cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(cors_origins),
            allow_methods=["GET", "POST", "DELETE"],
            allow_headers=["*"],
        )
    if token:
        expected = f"Bearer {token}".encode()

        @app.middleware("http")
        async def require_token(request: Any, call_next: Any) -> Any:
            given = request.headers.get("authorization", "").encode()
            if not hmac.compare_digest(given, expected):
                return JSONResponse({"error": "missing or wrong bearer token"}, status_code=401)
            return await call_next(request)

    # Added last, so it runs first: a request whose Host header is not ours never reaches a route.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[n.strip("[]") for n in names] + names)

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "db": str(db_path)}

    # REST bridge for the frontend explorer — translates JSON-RPC tool calls
    # into direct adapter calls so the frontend doesn't need MCP session setup.
    _adapter = adapter  # the same read-only connection as the MCP tools

    _engine = load_search_engine(db_path.parent, db_path.parent.parent) if (db_path.parent / "bm25_index.json").exists() else None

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
            if isinstance(result, list):
                raise ValueError("one statement per query")
            columns = result.get_column_names()
            return [dict(zip(columns, row)) for row in result.get_all()]

        try:
            if tool_name == "cypher":
                query_str = tool_args.get("query", "")
                reason = validate_read_query(query_str)
                if reason is not None:
                    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": f"Query rejected: {reason}"}}
                rows = _query_as_dicts(_inject_limit(query_str))
                content = [{"type": "text", "text": json.dumps(rows, default=str)}]
            elif tool_name == "query":
                if _engine is None:
                    content = [{"type": "text", "text": "Search index not available."}]
                else:
                    hits = _engine.search(tool_args.get("query", ""), top_k=tool_args.get("top_k", 10))
                    results = [
                        {"node_id": r.node_id, "score": r.score, "snippet": r.text_snippet, "sources": list(r.sources)}
                        for r in hits
                    ]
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
