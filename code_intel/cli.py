"""Click CLI entry point for the code-intelligence toolkit.

Provides subcommands:
  - ``build``: Build the complete code intelligence graph from a repository.
  - ``serve``: Start the MCP server over HTTP (for ngrok tunneling).
  - ``explore``: Serve the WASM graph explorer frontend locally.
  - ``synthesize``: Generate feature documentation from PR, commit range, or recent changes.
  - ``backfill-features``: Rebuild Pinecone + JSON index + _index.md from existing markdown.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
import webbrowser
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from code_intel.intent.models import EnrichmentState
    from code_intel.intent.store import IntentStore

import click
import uvicorn

from code_intel.explorer.app import create_serve_app
from code_intel.synthesis.assembler import assemble_context, split_context_by_directory
from code_intel.synthesis.index import FeatureIndex
from code_intel.synthesis.prompts import format_context_for_llm
from code_intel.synthesis.store import FeatureStore, _chunk_markdown_sections, _parse_frontmatter, write_feature_doc
from code_intel.synthesis.synthesizer import DEFAULT_MODEL, TOKEN_BUDGET, synthesize_feature, synthesize_parallel
from pipeline.call_tracer import trace_calls
from pipeline.community import detect_communities
from pipeline.coupling import detect_coupling
from pipeline.dead_code import detect_dead_code
from pipeline.entry_points import detect_entry_points
from pipeline.file_walker import walk_repo
from pipeline.heritage import analyze_heritage
from pipeline.import_resolver import resolve_imports
from pipeline.parser import parse_repo
from pipeline.process_detector import detect_processes
from pipeline.type_analyzer import analyze_types
from search.bm25 import build_bm25_index
from search.embeddings import build_embedding_index
from search.text_repr import generate_text_representations

DEFAULT_DB_PATH = ".code-intel/graph.db"
DEFAULT_PORT = 8765
MAX_PORT_ATTEMPTS = 3
_STATIC_DIR = Path(__file__).parent / "explorer" / "static"


def _validate_db(db: str) -> Path:
    """Validate that the database path exists, exit with a helpful message if not."""
    db_path = Path(db)
    if not db_path.exists():
        click.echo(
            f"Error: Database not found at '{db_path}'.\nRun `code-intel build` first to create the graph.",
            err=True,
        )
        sys.exit(1)
    return db_path


def _backfill_cross_references(store: "IntentStore", enrichment_state: "EnrichmentState") -> int:
    """Re-upsert existing commit/PR records with cross-reference metadata.

    For each entry in enrichment_state.enrichment_links, search for existing
    records (commit:{sha} and PR records) and re-upsert them with the
    linear_issue_id/notion_page_id fields populated. This enables bidirectional
    traversal: querying a Notion doc surfaces commits, and vice versa.
    """
    from code_intel.intent.models import IntentRecord

    updated = 0
    for pr_key, links in enrichment_state.enrichment_links.items():
        linear_id = links.get("linear_issue_id", "")
        notion_id = links.get("notion_page_id", "")
        if not linear_id and not notion_id:
            continue

        commit_sha = links.get("commit_sha", "")

        # Find existing records to backfill
        candidates: list[dict[str, Any]] = []
        if commit_sha:
            hits = store.search(commit_sha[:10], top_k=10, top_n=10, source_type="commit")
            candidates.extend(h for h in hits if h.get("fields", h).get("commit_sha", "").startswith(commit_sha[:10]))
        if pr_key.isdigit():
            for src_type in ("pr_description", "pr_review"):
                hits = store.search(f"PR #{pr_key}", top_k=10, top_n=10, source_type=src_type)
                candidates.extend(h for h in hits if str(h.get("fields", h).get("pr_number", "")) == pr_key)

        # Re-upsert each candidate with cross-reference metadata
        records_to_upsert: list[IntentRecord] = []
        for hit in candidates:
            fields = hit.get("fields", hit)
            record = IntentRecord(
                _id=hit.get("_id", fields.get("_id", "")),
                content=fields.get("content", ""),
                source_type=fields.get("source_type", ""),
                commit_sha=fields.get("commit_sha", ""),
                pr_number=fields.get("pr_number"),
                author=fields.get("author", ""),
                date=fields.get("date", ""),
                file_paths=fields.get("file_paths", []),
                symbol_ids=fields.get("symbol_ids", []),
                annotation_type=fields.get("annotation_type", ""),
                raw_text=fields.get("raw_text", ""),
                match_confidence=fields.get("match_confidence", ""),
                linear_issue_id=linear_id or fields.get("linear_issue_id", ""),
                notion_page_id=notion_id or fields.get("notion_page_id", ""),
            )
            records_to_upsert.append(record)

        if records_to_upsert:
            updated += store.upsert_batch(records_to_upsert)

    return updated


@click.group()
def cli() -> None:
    """Code Intelligence CLI."""
    pass


@cli.command()
@click.option("--repo", default=".", show_default=True, help="Repository root path")
@click.option("--db", default=DEFAULT_DB_PATH, show_default=True, help="Output KuzuDB path")
@click.option("--verbose", is_flag=True, default=False, help="Show progress for each stage")
@click.option("--enrich", is_flag=True, default=False, help="Run Notion + Linear enrichment after graph build")
@click.option("--full-enrichment", is_flag=True, default=False, help="Force complete re-enrichment (ignore incremental state)")
def build(repo: str, db: str, verbose: bool, enrich: bool, full_enrichment: bool) -> None:
    """Build the complete code intelligence graph from a repository.

    Pipeline stages (each enriches the in-memory KnowledgeGraph):
      1. walk_repo          File/Folder nodes from filesystem
      2. parse_repo         Function/Class/Method nodes via tree-sitter AST
      3. resolve_imports    IMPORTS edges between files
      4. trace_calls        CALLS edges between functions (4-tier confidence)
      5. detect_entry_points  Endpoint/Workflow/Activity nodes + ROUTES_TO edges
      6. analyze_heritage   EXTENDS/IMPLEMENTS edges from class inheritance
      7. analyze_types      USES_TYPE edges from type annotations
      8. detect_communities Community nodes + MEMBER_OF edges (Leiden algorithm)
      9. detect_processes   Process nodes + STEP_IN_PROCESS edges
     10. detect_dead_code   dead_status metadata on all symbol nodes
     11. detect_coupling    COUPLED_WITH edges from git co-change history
     12. bulk_load          Flush graph to KuzuDB
     13. build_bm25_index   BM25 keyword search index
     14. build_embeddings   Semantic vector index (optional, requires GCP credentials)
    """
    repo_path = Path(repo).resolve()
    if not (repo_path / ".git").exists():
        click.echo(f"Error: {repo_path} is not a git repository.", err=True)
        sys.exit(1)

    db_path = Path(db)
    output_dir = db_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)

    start = time.time()

    def _log(msg: str) -> None:
        if verbose:
            elapsed = time.time() - start
            click.echo(f"  [{elapsed:5.1f}s] {msg}")

    # Initialize KuzuDB (clean build)
    from code_intel.db import KuzuAdapter

    adapter = KuzuAdapter(db_path)
    adapter.init_db()
    adapter.drop_and_recreate()

    # ── Sequential critical path (Phases 2-5) ──
    _log("Walking repository...")
    graph = walk_repo(repo_path)
    _log(f"Found {graph.node_count} files/folders")

    _log("Parsing Python files...")
    graph, symbol_table = parse_repo(graph, repo_path)
    _log(f"Parsed {graph.node_count} nodes")

    _log("Resolving imports...")
    graph = resolve_imports(graph, symbol_table, repo_path)

    _log("Tracing calls...")
    graph = trace_calls(graph, symbol_table, repo_path)

    # ── Entry points (Phase 17+18) ──
    _log("Detecting entry points...")
    graph = detect_entry_points(graph, repo_path)

    # ── Analysis stages (Phases 6-10) ──
    _log("Analyzing heritage...")
    graph = analyze_heritage(graph, symbol_table, repo_path)

    _log("Analyzing types...")
    graph = analyze_types(graph, symbol_table, repo_path)

    _log("Detecting communities...")
    graph = detect_communities(graph, repo_path)

    _log("Detecting processes...")
    graph = detect_processes(graph, repo_path)

    _log("Detecting dead code...")
    graph = detect_dead_code(graph, repo_path)

    _log("Analyzing change coupling...")
    graph = detect_coupling(graph, repo_path)

    # ── Persist graph to KuzuDB ──
    _log("Saving to KuzuDB...")
    adapter.bulk_load(graph)

    # ── Search indexes (Phase 11) ──
    _log("Building text representations...")
    text_reprs = generate_text_representations(graph)

    _log("Building BM25 index...")
    bm25 = build_bm25_index(text_reprs)
    bm25.save(output_dir / "bm25_index.json")

    # Save text representations sidecar (used by MCP query tool)
    with open(output_dir / "text_representations.json", "w") as f:
        json.dump(text_reprs, f)

    _log("Building embedding index...")
    try:
        embedding = build_embedding_index(text_reprs, cache_dir=output_dir)
        embedding.save(output_dir / "embedding_index")
        _log("Embedding index saved")
    except Exception as exc:
        click.echo(f"  Warning: Embedding index skipped ({exc})", err=True)

    # ── Intent enrichment (Phase 14 + 21, gated on --enrich) ──
    if enrich:
        _log("Running intent enrichment pipeline...")

        pinecone_key = os.getenv("PINECONE_API_KEY")
        if not pinecone_key:
            click.echo("  Warning: PINECONE_API_KEY not set -- skipping enrichment", err=True)
        else:
            try:
                from code_intel.intent.store import IntentStore

                intent_store = IntentStore(api_key=pinecone_key)

                # Step 1: Extract commits (Phase 14)
                from code_intel.intent.commit_extractor import extract_commits

                _log("Extracting commit intent...")
                commit_count = extract_commits(repo_path, adapter, intent_store)
                _log(f"Upserted {commit_count} commit records")

                # Step 2: Extract PR data (Phase 14)
                from code_intel.intent.pr_enricher import enrich_with_pr_data

                _log("Extracting PR intent...")
                pr_count = enrich_with_pr_data(repo_path, intent_store)
                _log(f"Upserted {pr_count} PR records")

                # Step 3: Extract comments (Phase 14)
                from code_intel.intent.comment_extractor import extract_comments

                _log("Extracting comment intent...")
                comment_count = extract_comments(repo_path, adapter, intent_store)
                _log(f"Upserted {comment_count} comment records")

                # Step 4: Linear enrichment (Phase 21)
                linear_key = os.getenv("LINEAR_API_KEY")
                if linear_key:
                    from code_intel.intent.linear_enricher import enrich_with_linear_issues

                    _log("Enriching with Linear issues...")
                    linear_result = enrich_with_linear_issues(
                        repo_path,
                        intent_store,
                        linear_key,
                        full_enrichment=full_enrichment,
                        output_dir=output_dir,
                    )
                    _log(
                        f"Linear: {linear_result.records_upserted} records "
                        f"({linear_result.high_confidence} high, {linear_result.medium_confidence} medium, "
                        f"{linear_result.no_match} no-match, {linear_result.errors} errors)"
                    )
                else:
                    click.echo("  Warning: LINEAR_API_KEY not set -- skipping Linear enrichment", err=True)

                # Step 5: Notion enrichment (Phase 21)
                notion_token = os.getenv("NOTION_TOKEN")
                if notion_token:
                    from code_intel.intent.models import EnrichmentState
                    from code_intel.intent.notion_enricher import enrich_with_notion_docs

                    enrichment_state = EnrichmentState.load(output_dir)
                    _log("Enriching with Notion docs...")
                    notion_result = enrich_with_notion_docs(
                        intent_store,
                        notion_token,
                        enrichment_state,
                        full_enrichment=full_enrichment,
                    )
                    enrichment_state.save(output_dir)
                    _log(
                        f"Notion: {notion_result.records_upserted} records "
                        f"({notion_result.high_confidence} high, {notion_result.medium_confidence} medium, "
                        f"{notion_result.no_match} no-match, {notion_result.errors} errors)"
                    )
                else:
                    click.echo("  Warning: NOTION_TOKEN not set -- skipping Notion enrichment", err=True)

                # Step 6: Cross-reference backfill on existing commit/PR records
                # Per CONTEXT.md: update metadata on existing commit/PR records
                # with linear_issue_id/notion_page_id for bidirectional traversal.
                from code_intel.intent.models import EnrichmentState as _ES

                enrichment_state_final = _ES.load(output_dir)
                if enrichment_state_final.enrichment_links:
                    _log("Backfilling cross-references on existing commit/PR records...")
                    backfill_count = _backfill_cross_references(intent_store, enrichment_state_final)
                    _log(f"Backfilled {backfill_count} existing records with cross-references")

            except Exception as exc:
                click.echo(f"  Warning: Enrichment pipeline failed ({exc})", err=True)

    # ── Summary ──
    elapsed = time.time() - start
    click.echo(
        f"\nBuild complete in {elapsed:.1f}s\n"
        f"  Nodes: {graph.node_count}\n"
        f"  Edges: {graph.edge_count}\n"
        f"  Database: {db_path}\n"
        f"  BM25 index: {output_dir / 'bm25_index.json'}\n"
        f"  Text reprs: {output_dir / 'text_representations.json'}"
    )


@cli.command()
@click.option("--port", default=DEFAULT_PORT, show_default=True, help="Port to listen on")
@click.option("--db", default=DEFAULT_DB_PATH, show_default=True, help="Path to KuzuDB database")
@click.option("--verbose", is_flag=True, default=False, help="Show full request/response logging")
def serve(port: int, db: str, verbose: bool) -> None:
    """Start the MCP server over HTTP (JSON-RPC transport).

    Run ngrok in a second pane: ngrok http {port}
    """
    db_path = _validate_db(db)
    logging.basicConfig(level=logging.DEBUG if verbose else logging.WARNING)

    click.echo(
        f"Starting code-intel MCP server on port {port}...\n"
        f"  DB:           {db_path}\n"
        f"  MCP endpoint: http://localhost:{port}/mcp\n"
        f"  Health:       http://localhost:{port}/health\n"
        "Press Ctrl+C to stop. Restart after `code-intel build` to pick up a new graph."
    )

    app = create_serve_app(db_path, verbose=verbose)
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="debug" if verbose else "warning")


@cli.command()
@click.option("--port", default=DEFAULT_PORT, show_default=True, help="Port for frontend server")
@click.option("--db", default=DEFAULT_DB_PATH, show_default=True, help="Path to KuzuDB database")
def explore(port: int, db: str) -> None:
    """Serve the WASM graph explorer frontend (placeholder until Phase 16b/c)."""
    _validate_db(db)

    actual_port = port
    server: HTTPServer | None = None
    for attempt in range(MAX_PORT_ATTEMPTS):
        try:
            server = HTTPServer(("localhost", actual_port), SimpleHTTPRequestHandler)
            break
        except OSError:
            if attempt < MAX_PORT_ATTEMPTS - 1:
                click.echo(f"Port {actual_port} in use, trying {actual_port + 1}...")
                actual_port += 1
            else:
                click.echo(
                    f"Error: Could not find an available port after {MAX_PORT_ATTEMPTS} attempts.",
                    err=True,
                )
                sys.exit(1)

    assert server is not None  # for type checker -- loop always sets or exits

    url = f"http://localhost:{actual_port}"
    click.echo(f"Serving graph explorer at {url}\nPress Ctrl+C to stop.")

    threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    os.chdir(str(_STATIC_DIR))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


@cli.command()
@click.option("--db", default=DEFAULT_DB_PATH, show_default=True, help="Path to KuzuDB database")
@click.option("--model", default=DEFAULT_MODEL, show_default=True, help="Claude model for synthesis")
@click.option("--recent", is_flag=True, default=False, help="Synthesize all changes since last run")
@click.argument("scope", required=False)
def synthesize(db: str, model: str, recent: bool, scope: str | None) -> None:
    """Generate feature documentation from a PR, commit range, or recent changes.

    SCOPE can be a PR number (e.g. 42), a commit range (e.g. abc..def),
    or omitted when using --recent.
    """
    # Validate ANTHROPIC_API_KEY before doing any work
    if not os.getenv("ANTHROPIC_API_KEY"):
        click.echo("Error: ANTHROPIC_API_KEY not set.", err=True)
        sys.exit(1)

    # Exactly one of scope or --recent must be provided
    if recent and scope:
        click.echo("Error: Provide either SCOPE or --recent, not both.", err=True)
        sys.exit(1)
    if not recent and not scope:
        click.echo("Error: Provide a SCOPE (PR number or commit range) or use --recent.", err=True)
        sys.exit(1)

    db_path = _validate_db(db)

    scope_str = "recent" if recent else scope
    assert scope_str is not None  # guaranteed by validation above

    from code_intel.db import KuzuAdapter

    adapter = KuzuAdapter(db_path)
    adapter.init_db()

    # Create IntentStore if Pinecone key available (graceful degradation)
    intent_store = None
    if os.getenv("PINECONE_API_KEY"):
        try:
            from code_intel.intent.store import IntentStore

            intent_store = IntentStore()
        except Exception:
            click.echo("Warning: IntentStore init failed, continuing without intent data.", err=True)

    repo_path = Path.cwd()
    click.echo(f"Assembling context for scope: {scope_str}")
    ctx = assemble_context(adapter, intent_store, repo_path, scope_str)
    click.echo(f"Assembled context: {len(ctx.changed_symbols)} symbols, {len(ctx.changed_files)} files")

    # Output setup (shared between single and multi-doc paths)
    output_dir = Path("docs/features")
    index = FeatureIndex(output_dir)

    feature_store: FeatureStore | None = None
    if os.getenv("PINECONE_API_KEY"):
        try:
            feature_store = FeatureStore()
        except Exception:
            click.echo("Warning: FeatureStore init failed, continuing without Pinecone.", err=True)

    # Check if context is oversized and needs splitting
    estimated_tokens = len(format_context_for_llm(ctx)) // 4

    if estimated_tokens > TOKEN_BUDGET:
        chunks = split_context_by_directory(ctx)
        click.echo(f"Context oversized ({estimated_tokens:,} est. tokens), splitting into {len(chunks)} chunks")

        chunk_results = synthesize_parallel(chunks, model)
        click.echo(f"Synthesized {len(chunk_results)} of {len(chunks)} chunks")

        for chunk_ctx, chunk_result in chunk_results:
            output_path = write_feature_doc(chunk_result, chunk_ctx, output_dir, index, feature_store)
            click.echo(f"  Created: {output_path} ({chunk_result.schema_used} schema, {chunk_result.input_tokens} input tokens)")
    else:
        click.echo(f"Synthesizing with {model}...")
        result = synthesize_feature(ctx, model)
        output_path = write_feature_doc(result, ctx, output_dir, index, feature_store)
        click.echo(f"Created: {output_path} ({result.schema_used} schema, {result.input_tokens} input tokens)")


@cli.command("backfill-features")
@click.option("--docs-dir", default="docs/features", show_default=True, help="Path to feature docs directory")
def backfill_features(docs_dir: str) -> None:
    """Rebuild Pinecone + JSON index + _index.md from existing markdown files.

    This is the nuclear option for drift recovery: re-reads all markdown
    files, rebuilds the JSON index, regenerates _index.md, and optionally
    re-upserts all sections to Pinecone.
    """
    docs_path = Path(docs_dir)
    if not docs_path.exists():
        click.echo(f"Error: Directory not found: {docs_path}", err=True)
        sys.exit(1)

    # Rebuild JSON index from markdown files
    index = FeatureIndex(docs_path)
    count = index.rebuild_from_markdown(docs_path)
    click.echo(f"Rebuilt JSON index: {count} features indexed")

    # Regenerate _index.md
    index.generate_index_md(docs_path)
    click.echo("Regenerated _index.md")

    # Sync to Pinecone if API key is set
    if os.getenv("PINECONE_API_KEY"):
        try:
            store = FeatureStore()
            store.delete_namespace()
            click.echo("Cleared Pinecone features namespace")

            upserted = 0
            for md_file in sorted(docs_path.glob("*.md")):
                if md_file.name == "_index.md":
                    continue
                content = md_file.read_text()
                fm, body = _parse_frontmatter(content)
                if not fm:
                    continue
                slug = fm.get("slug", md_file.stem)
                sections = _chunk_markdown_sections(str(slug), body, fm)
                if sections:
                    store.upsert_feature(str(slug), sections)
                    upserted += len(sections)

            click.echo(f"Pinecone synced: {upserted} sections upserted")
        except Exception as exc:
            click.echo(f"Warning: Pinecone sync failed: {exc}", err=True)
    else:
        click.echo("Pinecone sync skipped (PINECONE_API_KEY not set)")


if __name__ == "__main__":
    cli()
