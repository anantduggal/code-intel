"""FastMCP HTTP transport wrapper for the code-intelligence MCP server.

Provides ``create_serve_app(db_path)`` which returns a FastAPI application with:
- CORS middleware (for ngrok / browser consumers)
- ``/health`` endpoint
- FastMCP streamable-HTTP transport mounted at ``/``

Tools are wired in via ``register_tools(mcp, adapter, ...)``.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import hmac
import json
import logging
import os
import tempfile
from collections.abc import AsyncIterator, Callable
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult
from pydantic import Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from code_intel.advanced.mcp import enabled_advanced_tools, register_advanced_tools
from code_intel.advanced.trace import DEFAULT_MAX_HOPS, DEFAULT_MAX_PATHS, TRACE_EDGE_TYPES
from code_intel.advanced.trace import trace as trace_paths
from code_intel.constants import ASIDE_EDGES, ASIDE_KINDS, RUNS, EdgeType, NodeKind
from code_intel.db import LINKS, SYMBOL_COLUMNS, BadQuestion, GraphStore, UnreadableDatabase, among, by_place
from code_intel.explorer.changes import changes_payload
from code_intel.explorer.drawing import draw, how
from code_intel.explorer.project import SURE, Project, about, find
from code_intel.extras import EXTRA_PACKAGES, MissingExtraError, has_extra, has_module, how_to_add
from code_intel.freshness.ask import up_to_date
from code_intel.freshness.options import project_of
from code_intel.freshness.revisions import graph_dir, resolve_graph, state_of
from code_intel.mcp.code import Source
from code_intel.mcp.descriptions import (
    CALLERS_DESCRIPTION,
    CONTEXT_DESCRIPTION,
    EXPLAIN_DESCRIPTION,
    IMPACT_DESCRIPTION,
    SEARCH_DESCRIPTION,
    SQL_DESCRIPTION,
)
from code_intel.mcp.envelope import Status, ref_error, text_of, tool_error
from code_intel.mcp.flagged import REVIEW_CONTEXT_DESCRIPTION, Flagged, load_review_context, review_context_reply
from code_intel.mcp.graph_state import FollowingFastMCP, GraphFollower, GraphState, LastLook
from code_intel.mcp.resolve import Resolution, are_versions, resolve_symbol
from code_intel.mcp.resources import register_resources
from code_intel.mcp.serving import ServingGraph, serving_graph
from code_intel.mcp.surface import (
    LONG_ANSWERS,
    REVIEW_TOOL,
    SHORT_ANSWER,
    compact_tools,
    enabled_tools,
    in_json,
    mark_tools,
    prune_tools,
    why_short,
)
from code_intel.mcp.surface import instructions as surface_instructions
from code_intel.mcp.tools.api_surface import register_api_surface_tool
from code_intel.mcp.tools.callers import callers_of_each, format_callers, symbols_of, which_of
from code_intel.mcp.tools.context import CODE_ALONE, CODE_SHORT, about_each, format_context
from code_intel.mcp.tools.coupling import format_coupling
from code_intel.mcp.tools.dead_code import forbid_unknown_arguments, format_dead_code
from code_intel.mcp.tools.detect_changes import format_detect_changes
from code_intel.mcp.tools.diff_impact import format_diff_impact
from code_intel.mcp.tools.explain import WHOLE, explain_topic, not_here, shorter
from code_intel.mcp.tools.feature_context import register_feature_context_tool
from code_intel.mcp.tools.impact import _TIER_ORDER, _batch_bfs, _batch_callees, name_places
from code_intel.mcp.tools.impact_answer import MAX_CALLEE_DEPTH, format_callees, format_impact_answer, impact_of_each
from code_intel.mcp.tools.link_doc import register_link_doc_tool
from code_intel.mcp.tools.list_features import register_list_features_tool
from code_intel.mcp.tools.query import format_query_results
from code_intel.mcp.tools.query_feature import register_query_feature_tool
from code_intel.mcp.tools.query_intent import register_query_intent_tool
from code_intel.mcp.tools.sql import DEFAULT_ROWS, answer_sql
from code_intel.models import is_aside
from search.bm25 import BM25Index
from search.build import BODY_INDEX_FILE, load_source_roots
from search.embeddings import EmbeddingIndex, _init_genai_client, make_cached_embed_query
from search.engine import SearchEngine, load_engine_neighbours, load_search_engine, looks_like_identifier
from search.hybrid import SearchResult
from search.literal import LiteralIndex, looks_like_literal
from search.local_embed import load_local_semantic
from search.symbols import load_symbol_index, normalize_name_query

logger = logging.getLogger(__name__)

_MCP_NAME = "code-intel"

#: Names the HTTP server answers to by default: loopback only (DNS-rebinding protection).
LOOPBACK_HOSTS: tuple[str, ...] = ("127.0.0.1", "localhost", "[::1]")
LOOPBACK_HOST_HEADERS: tuple[str, ...] = tuple(h for n in LOOPBACK_HOSTS for h in (n, f"{n}:*"))
LOOPBACK_ORIGINS: tuple[str, ...] = tuple(o for n in LOOPBACK_HOSTS for o in (f"http://{n}", f"http://{n}:*"))
#: Bind addresses that are not a name a client would send in its Host header.
WILDCARD_HOSTS: frozenset[str] = frozenset({"0.0.0.0", "::", ""})
# Server instructions: code_intel/mcp/surface.py (they name only the tools that are served).


def _intent_tools_status() -> tuple[bool, str]:
    """Whether the vector-store tools (query_intent, link_doc, query_feature) can be registered, and why not."""
    if not os.getenv("PINECONE_API_KEY"):
        return False, "PINECONE_API_KEY not set"
    if not has_module("pinecone"):
        return False, f"the optional 'intent' extra is not installed ({how_to_add(*EXTRA_PACKAGES['intent'])})"
    return True, ""


def _hybrid_fallback_warning() -> str:
    missing = "" if has_extra("embeddings") else f"the user can run {how_to_add(*EXTRA_PACKAGES['embeddings'])} and "
    return ("Warning: Hybrid unavailable (embeddings not configured) -- BM25 only. "
            f"For hybrid search, {missing}set GCP_CREDENTIALS_JSON.\n\n")

_VALID_MODES = {"hybrid", "bm25", "semantic"}
_DIRECTIONS = ("callers", "callees", "both")
#: The schema names the words, so no model has to guess them; another one is answered by the tool itself.
Direction = Annotated[str, Field(json_schema_extra={"enum": [*_DIRECTIONS]})]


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
    adapter: GraphStore,
    repo_path: str | None = None,
    db_path: Path | None = None,
    look: LastLook | None = None,
) -> ServingGraph | GraphStore:
    """Register MCP tools against the FastMCP instance; returns the graph that they read, in memory where it can be held.

    Args:
        mcp: The FastMCP server instance to register tools on.
        adapter: The stored graph.
        repo_path: Path to the git repository root (for git).
        db_path: Path to the graph database (for index loading).
        look: Where the question that is asked now finds what the look at the disk for it found.
    """
    files = graph_dir(db_path) if db_path else None  # of this graph, which need not lie beside its database
    if files:
        from code_intel.mcp.hubs import load_hubs

        adapter.impact_hubs, adapter.process_names = load_hubs(files)
    # Each revision registers fresh closures, so an in-flight request keeps
    # its own graph and symbol index even when the next server is ready.
    graph = serving_graph(adapter)
    staleness_header = ""
    # -- Load BM25 index (graceful degradation if not found) --
    bm25_index: BM25Index | None = None
    if files:
        bm25_path = files / "bm25_index.json"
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
    if files:
        text_repr_path = files / "text_representations.json"
        if text_repr_path.exists():
            try:
                with open(text_repr_path) as f:
                    text_reprs = json.load(f)
                logger.info("Loaded %d text representations", len(text_reprs))
            except Exception:
                logger.warning("Failed to load text representations", exc_info=True)

    # -- Load embedding index (graceful degradation if not found) --
    embedding_index: EmbeddingIndex | None = None
    if files:
        emb_path = files / "embedding_index"
        if Path(f"{emb_path}.npy").exists() and Path(f"{emb_path}_doc_ids.json").exists():
            try:
                embedding_index = EmbeddingIndex.load(emb_path)
                logger.info("Loaded embedding index from %s", emb_path)
            except Exception:
                logger.warning("Failed to load embedding index", exc_info=True)

    # -- Local embeddings first (search.local_embed): no API key, no network; the Gemini index is then not used --
    local = load_local_semantic(files) if files else None
    if local is not None:
        embedding_index = None
        logger.info("Semantic search: local model %s", local[1].name)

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
    embeddings_available = (embedding_index is not None and genai_client is not None) or local is not None
    search_engine: SearchEngine | None = None
    roots = load_source_roots(files, repo_path) if files else {}
    source = Source(roots, files) if files else None

    def files_now() -> Source | None:
        return source.at(look.seen) if source is not None and look is not None else source

    if bm25_index is not None:
        semantic = local[0] if local is not None else None
        if embeddings_available and embedding_index is not None and cached_embed is not None:
            _emb_index, _embed = embedding_index, cached_embed

            def semantic(q: str, k: int) -> list[tuple[str, float]]:
                return _emb_index.search(_embed(q), top_k=k)

        body_index: BM25Index | None = None
        body_path = files / BODY_INDEX_FILE if files else None
        if body_path is not None and body_path.exists():
            try:
                body_index = BM25Index.load(body_path)
            except Exception:
                logger.warning("Failed to load body index from %s", body_path, exc_info=True)
        symbols = load_symbol_index(files) if files else None
        search_engine = SearchEngine(
            meta=bm25_index,
            text_reprs=text_reprs,
            symbols=symbols,
            semantic=semantic,
            body=body_index,
            literal=LiteralIndex(symbols, roots) if symbols is not None and roots else None,
            neighbours=load_engine_neighbours(files, symbols) if files else None,
        )
        if local is not None:
            search_engine.semantic_weight = local[1].semantic_weight
        logger.info("Search engine ready (%s)", "BM25 + semantic" if semantic else "BM25 only")

    # -- The change under review, when the server is given its review context: the places its checks flagged go first
    # in every reply that names them, and review_context answers from it (code_intel.mcp.flagged); without it, replies
    # are as they were and there is no review_context tool.
    review = load_review_context()
    flagged = Flagged.of(review, search_engine.symbols if search_engine is not None else None)

    def marked(text: str) -> str:
        return flagged.mark(text) if flagged is not None else text

    # This closure, the adapter and both indexes belong to one server revision.
    # Replacing the revision retires the cache. Never cache live literal searches
    # or provider results, which can change independently of the graph.
    @lru_cache(maxsize=256)
    def identifier_results(text: str, limit: int, tests: bool, kinds: tuple[str, ...], scope: str | None):
        assert search_engine is not None
        return search_engine.search(text, top_k=limit, mode="bm25", include_tests=tests, kinds=kinds, scope=scope)

    def ranked(text, mode, limit, tests, kinds, scope):
        assert search_engine is not None
        # A compound identifier absent from the symbol table can fall back
        # to live source, even if it doesn't look like a literal.
        if (mode == "bm25" and 0 < limit <= 50 and len(text) <= 256
                and len(kinds or ()) <= 32 and sum(map(len, kinds or ())) <= 256
                and (scope is None or len(scope) <= 32) and not looks_like_literal(text)
                and (search_engine.literal is None or not looks_like_identifier(text)
                     or (search_engine.symbols and search_engine.symbols.exact(text)))):
            return identifier_results(text, limit, tests, tuple(kinds or ()), scope)
        return search_engine.search(text, top_k=limit, mode=mode, include_tests=tests, kinds=kinds, scope=scope)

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
                or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.
            include: Sections to expand. Default compact numbered list.
                Use ["all"] for full output, or selective tags: snippets, process_groups, rank_detail.
            kinds: Keep only these node kinds, e.g. ["Class"] or ["Function", "Method"].
            include_tests: Set false to leave test code out.

        An exact symbol name ranks that symbol first; a pasted string (error message, log line) finds the code
        that contains it.

        Output: Numbered results with symbol ID, kind, file:line, score. Grouped by process where include asks for it.

        Related: context (details for a result) | impact (blast radius) | dead_code (unreachable symbols)
        """
        if bm25_index is None:
            return staleness_header + "Search index not available. Run the build pipeline first to create the index."

        # Resolve effective mode with fallback
        effective_mode, fallback, error = _resolve_search_mode(mode, embeddings_available)
        if error is not None:
            return staleness_header + error

        assert search_engine is not None
        filter_scope = scope if search_engine.can_filter else None
        try:
            results = ranked(query, effective_mode, top_k, include_tests, kinds, filter_scope)
        except ValueError as exc:
            return staleness_header + str(exc)

        asks_for_groups = bool({"all", "process_groups"}.intersection(include or ()))
        process_groups = _build_process_groups(results, graph) if asks_for_groups else None

        # Build warning prefix if fallback
        warning = _hybrid_fallback_warning() if fallback else ""

        return warning + marked(format_query_results(
            results, process_groups, staleness_header + search_engine.notice,
            include_hints=include_hints, include=include,
            mode=effective_mode, fallback=fallback, scope=scope, prefiltered=search_engine.can_filter, query=query,
        ))

    # Core tools: plain-text answers, and CallToolResult(isError=True) with a status when they cannot answer.
    # structured_output=False: no output schema (smaller tools/list, and error results pass through unchanged).

    @mcp.tool(description=SEARCH_DESCRIPTION, structured_output=False)
    async def search(query: str, kinds: list[str] | None = None) -> str | CallToolResult:
        if search_engine is None:
            return tool_error(Status.NO_INDEX, "Search index not available. Run `code-intel build` first.")
        mode = "hybrid" if embeddings_available else "bm25"
        try:
            results = ranked(query, mode, 10, True, kinds, None)
        except ValueError as exc:
            return tool_error(Status.BAD_INPUT, str(exc))
        return marked(format_query_results(
            results, None, staleness_header + search_engine.notice, include_hints=False,
            prefiltered=search_engine.can_filter, query=query,
        ))

    def short() -> str:
        """Why the client that asks would get only a part of a long answer; "" where it gets all of it, or nobody asks over a connection."""
        try:
            client = mcp.get_context().session.client_params
        except ValueError:
            return ""
        return why_short(client.clientInfo if client is not None else None)

    @mcp.tool(description=EXPLAIN_DESCRIPTION, structured_output=False)
    async def explain(topic: str) -> str | CallToolResult:
        if search_engine is None:
            return tool_error(Status.NO_INDEX, "Search index not available. Run `code-intel build` first.")
        sizes = shorter(why) if (why := short()) else WHOLE
        told = explain_topic(topic, search_engine, graph, source, sizes)
        return marked(staleness_header + told) if told is not None else tool_error(Status.NOT_FOUND, not_here(topic, search_engine, graph, source, sizes))

    def _resolve(symbol_id: str) -> Resolution:
        return resolve_symbol(symbol_id, graph, search_engine.symbols if search_engine is not None else None)

    def _unresolved(r: Resolution) -> CallToolResult:
        if r.candidates:
            return tool_error(Status.AMBIGUOUS, r.message, candidates=r.candidates[:20], total_candidates=len(r.candidates))
        return tool_error(Status.NOT_FOUND, r.message)

    @mcp.tool(description=CALLERS_DESCRIPTION, structured_output=False)
    async def callers(symbol: str) -> str | CallToolResult:
        r, asked = _resolve(symbol), normalize_name_query(symbol)
        named = symbols_of(asked, r.candidates, graph)
        if len(named) > 1 and (each := callers_of_each(asked, named, graph, staleness_header, files_now(), adapter)):
            return marked(each)
        if r.node_id is not None or len(named) == 1:
            return marked(r.message + format_callers(r.node_id or named[0], graph, staleness_header, files_now(), adapter))
        if named:
            return tool_error(Status.AMBIGUOUS, which_of(asked, named, graph), candidates=named[:20], total_candidates=len(named))
        return _unresolved(r)

    @mcp.tool(description=CONTEXT_DESCRIPTION, structured_output=False)
    async def context(symbol: str, include: list[str] | None = None) -> str | CallToolResult:
        whole, names = _resolve(symbol), [name for name in map(str.strip, symbol.split(",")) if name]
        if are_versions([i for i in whole.candidates if not is_aside(i)] or whole.candidates):  # with the field of the name, if it has one
            found = {i: Resolution(i) for i in whole.candidates}
        elif whole.node_id is not None or whole.candidates or len(names) < 2:
            return _about(whole, include)
        else:
            found = {name: _resolve(name) for name in names}
        if all(r.node_id is None for r in found.values()):
            return tool_error(Status.NOT_FOUND, "\n\n".join(r.message for r in found.values()))
        most, room, weigh = (SHORT_ANSWER, CODE_SHORT, in_json) if short() else (LONG_ANSWERS["context"] - 3_000, CODE_ALONE, len)
        return about_each(
            list(found),
            lambda name, room: text_of(_about(found[name], include, room)),
            alone=include == ["code"],
            most=most,
            room=room,
            weigh=weigh,
        )

    def _about(r: Resolution, include: list[str] | None, code_room: int | None = None) -> str | CallToolResult:
        if r.node_id is None:
            return _unresolved(r)
        is_short = bool(short())
        return marked(r.message + format_context(
            r.node_id, graph, staleness_header, include_hints=False, include=include or ["code", "callers", "callees"], source=source,
            code_room=code_room or (CODE_SHORT if include == ["code"] and is_short else None), weigh=in_json if is_short else len,
        ))

    @mcp.tool(description=IMPACT_DESCRIPTION, structured_output=False)
    async def impact(
        symbol: str, max_depth: int | None = None, include: list[str] | None = None, direction: Direction = "callers"
    ) -> str | CallToolResult:
        if direction not in _DIRECTIONS:
            return tool_error(Status.BAD_INPUT, f"direction is callers, callees or both, not {direction!r}")
        r, asked = _resolve(symbol), normalize_name_query(symbol)
        index = search_engine.symbols if search_engine is not None else None
        named = symbols_of(asked, r.candidates, graph) if direction == "callers" else []
        if len(named) > 1 and (each := impact_of_each(asked, named, graph, max_depth, staleness_header, index, include, files_now(), adapter)):
            return marked(each)
        if r.node_id is None:
            return _unresolved(r)
        parts = []
        if direction != "callees":
            parts.append(format_impact_answer(r.node_id, graph, max_depth, staleness_header, index, include, files_now(), adapter))
        if direction != "callers":
            depth = MAX_CALLEE_DEPTH if max_depth is None else max_depth
            parts.append(format_callees(r.node_id, graph, depth, "" if parts else staleness_header, roots=roots))
        return marked(r.message + "\n\n".join(parts))

    if review is not None:

        @mcp.tool(name=REVIEW_TOOL, description=REVIEW_CONTEXT_DESCRIPTION, structured_output=False)
        async def review_context(tokens: int = 12000, flag: str | None = None, page: int = 1) -> str:
            return review_context_reply(review, tokens, flag, page)

    @mcp.tool(structured_output=False)
    async def detect_changes(
        ref: str | None = None, scope: str | None = None, include_hints: bool = True
    ) -> str | CallToolResult:
        """Map git diff to graph symbols: see which functions/classes changed.

        Args:
            ref: Git ref to diff against (e.g. "HEAD~3", "main..HEAD"). Default: working tree vs HEAD.
            scope: Repo filter -- "fe" (Frontend TypeScript), "be" (backend Python),
                or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.

        Output: Changed symbols grouped by file, plus unmapped files list.

        Related: impact (blast radius for changed symbol) | context (details) | coupling (co-change files)
        """
        if (err := ref_error(repo_path or "", ref)) is not None:
            return err
        return format_detect_changes(
            adapter, repo_path or "", ref, staleness_header, include_hints=include_hints, scope=scope
        )

    @mcp.tool(structured_output=False)
    async def review_skills(ref: str = "HEAD~1..HEAD") -> str | CallToolResult:
        """Review skills whose triggers fire on a change: name, one line, where and why. No checks yet.

        Args:
            ref: Git range to review (e.g. "main..HEAD").

        Related: review_skill (one skill's checks) | review_view (what a skill reads about one symbol)
        """
        from code_intel.mcp.tools.review_skills import format_matches

        if (err := ref_error(repo_path or "", ref)) is not None:
            return err
        return format_matches(Path(repo_path or "."), ref)

    @mcp.tool(structured_output=False)
    async def review_skill(name: str) -> str:
        """One review skill's checks and the views it reads (names from review_skills)."""
        from code_intel.mcp.tools.review_skills import format_skill

        return format_skill(name)

    @mcp.tool(structured_output=False)
    async def review_view(ref: str, node: str, view: str) -> str | CallToolResult:
        """One view a review skill reads, for one changed symbol: its callers or its contract, by fact id.

        Args:
            ref: Git range, as given to review_skills.
            node: A node id that review_skills listed.
            view: "callers" or "contract".
        """
        from code_intel.mcp.tools.review_skills import format_view

        if (err := ref_error(repo_path or "", ref)) is not None:
            return err
        return format_view(Path(repo_path or "."), ref, node, view)

    @mcp.tool(structured_output=False)
    async def diff_impact(
        ref: str | None = None,
        max_depth: int = 3,
        scope: str | None = None,
        include_hints: bool = True,
        include: list[str] | None = None,
    ) -> str | CallToolResult:
        """Blast radius for all changed symbols in a diff -- one call, full picture.

        Args:
            ref: Git ref to diff against (e.g. "HEAD~3", "main..HEAD"). Default: working tree vs HEAD.
            max_depth: BFS traversal depth (default 3).
            scope: Repo filter -- "fe" (Frontend TypeScript), "be" (backend Python),
                or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.
            include: Sections to expand. Default compact merged tier counts.
                Use ["all"] for full output, or selective tags: summary, per_symbol, processes.

        Output: Merged blast radius (deduplicated union) + per-symbol tier breakdowns.

        Related: detect_changes (list changed symbols) | impact (single symbol blast radius) | context (symbol details)
        """
        if (err := ref_error(repo_path or "", ref)) is not None:
            return err
        return format_diff_impact(
            adapter, repo_path or "", ref, max_depth,
            staleness_header, include_hints=include_hints, include=include, scope=scope,
        )

    @mcp.tool(structured_output=False)
    async def dead_code(
        path: str | None = None,
        language: str | None = None,
        kind: str | None = None,
        limit: int = 30,
        include_tests: bool = False,
        include: list[str] | None = None,
        include_hints: bool = True,
        scope: str | None = None,
    ) -> str | CallToolResult:
        """Code to delete: confirmed-dead symbols grouped by file, each with path:line, kind and the evidence.

        Args:
            path: File or folder prefix (e.g. "app/api/"). Default: the whole graph.
            language: Only this language: python, typescript, javascript, go, rust, java, c, cpp.
            kind: Only this kind: function, method, class, constant, component, hook, import.
            limit: Most symbols listed (default 30); the rest are counted.
            include_tests: Also list dead symbols in test files (default false).
            include: ["possibly_dead"] adds the possibly-dead tier (test-only callers, one low-confidence
                caller, deprecated); ["all"] the same. Default: confirmed only.
            include_hints: Set false to drop the Next Steps section.
            scope: Deprecated alias for language: "be" = python, "fe" = typescript/javascript.

        Output: "# Dead code: N confirmed in M files", then per file (densest first) one line per symbol:
            "- L<line> `name` (Kind): 0 callers; 0 name reads outside its definition; not exported, ...".
        Unknown arguments or values are an error (bad_input), never ignored.

        Related: context (inspect one symbol) | callers (who calls it) | impact (what depends on it)
        """
        return format_dead_code(
            adapter, path, staleness_header, include_hints=include_hints, include=include, scope=scope,
            language=language, kind=kind, limit=limit, include_tests=include_tests,
        )

    forbid_unknown_arguments(mcp, "dead_code")

    @mcp.tool()
    async def coupling(file_path: str, scope: str | None = None, include_hints: bool = True) -> str:
        """Show files that historically change together with the given file.

        Args:
            file_path: File to analyze (e.g. "app/api/auth.py").
            scope: Repo filter -- "fe" (Frontend TypeScript), "be" (backend Python),
                or null (all repos, partitioned in output).
            include_hints: Set false to suppress Next Steps section.

        Output: Table of coupled files with Jaccard scores, co-change counts, recent commits.

        Related: detect_changes (find recently changed files) | impact (blast radius) | context (symbol details)
        """
        return format_coupling(adapter, file_path, staleness_header, include_hints=include_hints, scope=scope)

    _sql_schema = (
        f"Table CodeNode({SYMBOL_COLUMNS})\n"
        "Table CodeRelation(source_id, target_id, type, confidence, metadata): both ends are a CodeNode.id\n"
        f"kind: {', '.join(k.value for k in NodeKind)}\n"
        f"type: {', '.join(e.value for e in EdgeType)}"
    )

    @mcp.tool(description=SQL_DESCRIPTION, structured_output=False)
    async def sql(query: str, limit: int = DEFAULT_ROWS) -> str | CallToolResult:
        try:
            return await answer_sql(adapter, query, staleness_header, limit)
        except BadQuestion as exc:
            if exc.refused:
                return tool_error(Status.REJECTED, f"Query rejected: {exc}.", reason=str(exc))
            return tool_error(Status.BAD_INPUT, f"Query error: {exc}\n\n{_sql_schema}")  # so the next one can be right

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
    register_api_surface_tool(mcp, adapter, staleness_header)

    if intent_tools:
        try:
            from code_intel.synthesis.store import FeatureStore

            feature_store = FeatureStore(api_key=pinecone_key)
            register_query_feature_tool(mcp, feature_store)
            logger.info("Registered feature query tool (query_feature)")
        except Exception:
            logger.warning("Failed to initialize feature store -- query_feature skipped", exc_info=True)

    # -- Advanced tools (trace, span, ...): opt-in via CODE_INTEL_TOOLS or [mcp] tools in .code-intel.toml --
    advanced = register_advanced_tools(
        mcp, adapter, repo_path=repo_path, staleness_header=staleness_header, db_path=db_path
    )

    # -- Register resources --
    register_resources(mcp, adapter, repo_path or "", db_path)

    # -- Serve only the selected tools (CODE_INTEL_TOOLS; default: the six core tools) --
    prune_tools(mcp, enabled_tools() | set(advanced) | ({REVIEW_TOOL} if review is not None else set()))
    compact_tools(mcp)
    mark_tools(mcp)
    return graph


def _build_process_groups(
    results: list[SearchResult],
    adapter: GraphStore | ServingGraph,
) -> dict[str, list[SearchResult]] | None:
    """Group results by process using STEP_IN_PROCESS edges in the graph.

    Empty when no result is in a process, None when the graph cannot say.
    """
    if not results:
        return {}

    node_ids = [r.node_id for r in results]
    result_map = {r.node_id: r for r in results}

    names = getattr(adapter, "process_names", None)
    if isinstance(adapter, ServingGraph):
        names = adapter.processes(node_ids)
    if isinstance(names, dict):
        rows = [(node_id, name) for node_id in node_ids for name in names.get(node_id, ())]
    else:
        # Query STEP_IN_PROCESS edges for all result node_ids
        try:
            rows = adapter.query(
                f"SELECT a.id, b.name FROM {LINKS} WHERE r.type = 'STEP_IN_PROCESS' AND a.id {among('node_ids')}",
                {"node_ids": node_ids},
            )
        except Exception:
            logger.warning("Process grouping query failed", exc_info=True)
            return None

    if not rows:
        return {}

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

    return groups


#: Most dependents one /api/mcp `impact` answer carries (the counts always cover all of them).
IMPACT_MAX_SYMBOLS = 2000


def impact_payload(adapter: GraphStore, symbol_id: str, max_depth: int = 3) -> dict[str, Any]:
    """The `impact` tool's blast radius as JSON for the explorer's overlay: the same BFS and tiers, ranked
    tier first, then path confidence (high first), then depth; plus what the symbol calls (downstream)."""
    depth = max(1, min(int(max_depth), 5))
    tiers = _batch_bfs(adapter, symbol_id, depth)
    name_places(adapter, tiers)
    counts = {t: len(tiers[t]) for t in _TIER_ORDER}
    ranked = [
        {**{k: v for k, v in sym.items() if k != "uses"}, "tier": tier}
        for tier in _TIER_ORDER
        for sym in sorted(tiers[tier], key=lambda s: (-s["path_confidence"], s["depth"], s["id"]))
    ]
    return {
        "symbol_id": symbol_id,
        "max_depth": depth,
        "counts": counts,
        "total": len(ranked),
        "truncated": len(ranked) > IMPACT_MAX_SYMBOLS,
        "affected": ranked[:IMPACT_MAX_SYMBOLS],
        "callees": _batch_callees(adapter, symbol_id),
    }


def trace_payload(adapter: GraphStore, args: dict[str, Any]) -> dict[str, Any]:
    """The path overlay's answer: the `trace` tool's own search and ranking as JSON, hops capped at 8, paths at 10.

    Served to the local page whether or not the opt-in MCP tool is enabled, since it only reads. `all_edges` means
    the tool's whole TRACE_EDGE_TYPES list, so the page keeps no copy of it. Without it a path follows what runs what, as "calls only"
    does in a drawing, and leads from a route to its handler. To a field it leads by who reads or sets it, the only links that a field has."""
    types = tuple(TRACE_EDGE_TYPES) if args.get("all_edges") else (args.get("edge_types") or (*RUNS, EdgeType.ROUTES_TO))
    ends = {"ids": [str(args.get("source", "")), str(args.get("target", ""))], "kinds": list(ASIDE_KINDS)}
    if adapter.query(f"SELECT id FROM CodeNode WHERE id {among('ids')} AND kind {among('kinds')}", ends):
        types = tuple(dict.fromkeys([*types, *ASIDE_EDGES]))
    result = trace_paths(
        adapter, str(args.get("source", "")), str(args.get("target", "")),
        max_hops=max(1, min(int(args.get("max_hops", DEFAULT_MAX_HOPS)), 8)),
        max_paths=max(1, min(int(args.get("max_paths", DEFAULT_MAX_PATHS)), 10)),
        edge_types=types,
    )
    said = result.as_dict()
    for way in [*said["paths"], *([said["reverse"]] if said["reverse"] else [])]:
        way["sure"] = way["confidence"] >= SURE
        for step in way["steps"]:
            step["sure"] = step["edge_confidence"] >= SURE
            step["how"] = how(step["via"], step["edge_confidence"], step["called_at"]) if step["via"] else ""
    return said


def _empty_graph(load: Callable[[Path, str | None], GraphState]) -> GraphState:
    """A graph without a symbol, in a folder that goes with it."""
    folder = tempfile.TemporaryDirectory(prefix="code-intel-", ignore_cleanup_errors=True)
    path = Path(folder.name) / "graph.db"
    with contextlib.closing(GraphStore(path)) as adapter:
        adapter.init_db()
    state = load(path, None)
    state.cached("folder", lambda: folder)
    return state


def create_mcp_server(
    db_path: Path,
    verbose: bool = False,
    adapter: GraphStore | None = None,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
    repo_path: str | Path | None = None,
    now: Callable[..., Path] = up_to_date,
) -> FastMCP:
    """Create and configure the FastMCP server with registered tools.

    Args:
        db_path: Path to the graph database.
        verbose: Enable verbose logging when True.
        adapter: An open adapter to share; by default the database is opened read-only here.
        allowed_hosts: Host headers the HTTP transport accepts (DNS-rebinding protection); default loopback only.
        allowed_origins: Origin headers it accepts; default loopback only.
        now: What gives the graph of the code as it is, for each question.

    Returns:
        A configured FastMCP instance with tools registered. Without ``adapter`` it follows the
        state directory's published revision: each request checks ``CURRENT`` and a new
        revision is loaded and swapped in (hot reload, :mod:`code_intel.mcp.graph_state`).
    """
    if verbose:
        logging.basicConfig(level=logging.DEBUG)

    # The repo the graph was built from (detect_changes / diff_impact run git there): --repo, else the root recorded
    # in the published revision's build manifest, else the folder above the state directory.
    from pipeline.fingerprint import resolve_repo_root

    given, repo_path = repo_path, str(resolve_repo_root(Path(db_path), repo_path))

    transport_security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts if allowed_hosts is not None else list(LOOPBACK_HOST_HEADERS),
        allowed_origins=allowed_origins if allowed_origins is not None else list(LOOPBACK_ORIGINS),
    )
    served = enabled_tools() | set(enabled_advanced_tools(repo_path))
    if load_review_context() is not None:
        served |= {REVIEW_TOOL}
    if not _intent_tools_status()[0]:
        served = served - {"query_intent", "link_doc", "query_feature"}
    settings: dict[str, Any] = {
        "name": _MCP_NAME,
        "instructions": surface_instructions(served),
        "stateless_http": True,
        "transport_security": transport_security,
    }
    if adapter is not None:  # a shared adapter pins the server to that database
        mcp = FastMCP(**settings)
        register_tools(mcp, adapter, repo_path=repo_path, db_path=resolve_graph(db_path))
        return mcp

    def load(path: Path, rev: str | None) -> GraphState:
        revision_adapter = GraphStore(path)
        revision_adapter.init_db(read_only=True)
        inner, look = FastMCP(name=_MCP_NAME), LastLook()
        graph = register_tools(inner, revision_adapter, repo_path=repo_path, db_path=path, look=look)
        return GraphState(db_path=path, rev=rev, adapter=revision_adapter, mcp=inner, graph=graph, look=look)

    follower = GraphFollower(db_path, load, given, now)
    can_build = project_of(db_path, given) is not None
    if resolve_graph(db_path).exists() or not can_build:
        try:
            follower.get()  # load now, so a missing or broken graph fails at start
        except UnreadableDatabase:  # mostly one of a version before: the first question builds it again, or it is read as it is
            if can_build:
                follower.start_with(_empty_graph(load))
            else:
                follower.ask()
    else:  # a project without a graph: the tools are there at once, and the first question builds it
        follower.start_with(_empty_graph(load))
    follower.watch()  # load each new revision when it is published, not on the first request after it
    return FollowingFastMCP(follower, **settings)


def create_serve_app(
    db_path: Path,
    verbose: bool = False,
    host: str = "127.0.0.1",
    allowed_hosts: tuple[str, ...] = (),
    cors_origins: tuple[str, ...] = (),
    token: str | None = None,
    repo_path: str | Path | None = None,
    now: Callable[..., Path] = up_to_date,
) -> FastAPI:
    """Create the full FastAPI application wrapping the MCP server.

    Secure by default: the database is opened read-only; requests must carry a loopback Host header (plus ``host``
    and ``allowed_hosts`` when given), which blocks DNS rebinding; CORS is off unless ``cors_origins`` are given;
    and with ``token`` every request needs ``Authorization: Bearer <token>``.

    Args:
        db_path: Path to the graph database.
        verbose: Enable verbose logging when True.
        host: The address the server binds (added to the accepted Host headers unless it is a wildcard).
        allowed_hosts: Further Host header names to accept (e.g. a public hostname in front of the server).
        cors_origins: Browser origins allowed to call the server (none by default).
        token: Shared secret required as a bearer token on every request.
        now: As for :func:`create_mcp_server`.

    Returns:
        A FastAPI app with /health, the /api/mcp bridge, and the MCP transport mounted at /.
    """
    names = sorted(set(LOOPBACK_HOSTS) | set(allowed_hosts) | ({host} if host not in WILDCARD_HOSTS else set()))
    mcp = create_mcp_server(
        db_path,
        verbose,
        allowed_hosts=[h for n in names for h in (n, f"{n}:*")],
        allowed_origins=list(LOOPBACK_ORIGINS) + list(cors_origins),
        repo_path=repo_path,
        now=now,
    )
    follower: GraphFollower = mcp.graph_follower  # type: ignore[attr-defined]
    from pipeline.fingerprint import resolve_repo_root

    # The repo the changes overlay diffs, found as create_mcp_server finds it (--repo / CODE_INTEL_REPO, the root the
    # build recorded, then the folder above .code-intel), so a graph stored elsewhere still diffs its own repo.
    repo_root = resolve_repo_root(Path(db_path), repo_path)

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
        state = follower.get()
        return {"status": "ok", "db": str(state.db_path), "revision": state.rev or ""}

    def _bridge_engine(state: GraphState) -> Any:
        index_dir = graph_dir(state.db_path)
        return state.cached(
            "engine",
            lambda: load_search_engine(index_dir, repo_root) if (index_dir / "bm25_index.json").exists() else None,
        )

    # REST bridge for the frontend explorer — translates JSON-RPC tool calls
    # into direct adapter calls so the frontend doesn't need MCP session setup.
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

        try:
            state = await asyncio.to_thread(follower.ask)  # of the code as it is now, as for the MCP tools
            _adapter = state.adapter
            _engine = _bridge_engine(state)

            def _query_as_dicts(columns: str, source: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
                """The rows, each value under the name its column has in the query."""
                return [dict(zip(columns.split(", "), row, strict=True)) for row in _adapter.query(f"SELECT {columns} {source}", params)]

            if tool_name in ("query", "search"):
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
                    "n.id, n.name, n.kind, n.file_path, n.start_line, n.end_line, n.docstring, r.type, m.id, m.name, m.kind, m.file_path",
                    "FROM CodeNode n LEFT JOIN Link r ON r.source = n.num LEFT JOIN CodeNode m ON m.num = r.target WHERE n.id = :id",
                    {"id": symbol_id},
                )
                content = [{"type": "text", "text": json.dumps(rows, default=str)}]
            elif tool_name == "changes":
                # The changes overlay: a diff's blast radius as lists (diff_impact's pieces; see changes.py).
                payload = changes_payload(_adapter, str(repo_root), tool_args.get("ref"), tool_args.get("max_depth", 3))
                content = [{"type": "text", "text": json.dumps(payload, default=str)}]
            elif tool_name in ("drawing", "find"):
                # What the page draws, and its search box (see drawing.py).
                project = state.cached("project", lambda: Project(_adapter, Path(repo_root), state_of(follower.db), state.graph))
                payload: Any
                if tool_name == "find":
                    payload = find(project, _engine, str(tool_args.get("text", "")))
                else:
                    scope, question = ({k: str(v) for k, v in (tool_args.get(name) or {}).items()} for name in ("scope", "question"))
                    asked = (scope, question, int(tool_args.get("names") or 0))
                    # A diff is of the files as they are now, all else of this build: the last ones are kept.
                    drawn = state.cached("drawn", lambda: functools.lru_cache(32)(lambda key: draw(project, *json.loads(key))))
                    payload = draw(project, *asked) if "changes" in question else drawn(json.dumps(asked))
                    payload = about(project) | payload
                content = [{"type": "text", "text": json.dumps(payload)}]
            elif tool_name == "trace":
                content = [{"type": "text", "text": json.dumps(trace_payload(_adapter, tool_args), default=str)}]
            elif tool_name == "impact":
                payload = impact_payload(_adapter, str(tool_args.get("symbol_id", "")), tool_args.get("max_depth", 3))
                content = [{"type": "text", "text": json.dumps(payload, default=str)}]
            elif tool_name == "dead_code":
                top_k = tool_args.get("top_k", 50)
                rows = _query_as_dicts(
                    "n.id, n.name, n.kind, n.file_path, n.metadata",
                    f"FROM CodeNode n WHERE instr(n.metadata, 'dead_reason') > 0 ORDER BY {by_place('n')} LIMIT {int(top_k)}",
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

        @app.get("/explorer", include_in_schema=False)
        def explorer_slash() -> RedirectResponse:
            # The page is mounted at /explorer/; without the slash a request fell through to the MCP app (a 404).
            return RedirectResponse("/explorer/", status_code=307)

        app.mount("/explorer", StaticFiles(directory=str(static_dir), html=True), name="explorer")

    app.mount("/", mcp_starlette)
    return app
