"""``code-intel synthesize`` and ``code-intel backfill-features``: the feature docs that a model writes."""

from __future__ import annotations

import os
from pathlib import Path

import click

from code_intel.cli import DEFAULT_DB_PATH, _fail, _validate_db
from code_intel.extras import EXTRA_PACKAGES, has_extra, how_to_add
from code_intel.for_others import for_others
from code_intel.freshness.ask import up_to_date
from code_intel.review.snapshot import NamedFiles
from code_intel.synthesis.assembler import assemble_context, split_context_by_directory
from code_intel.synthesis.frontmatter import parse_frontmatter
from code_intel.synthesis.index import FeatureIndex
from code_intel.synthesis.prompts import format_context_for_llm
from code_intel.synthesis.store import FeatureStore, _chunk_markdown_sections, write_feature_doc
from code_intel.synthesis.synthesizer import DEFAULT_MODEL, TOKEN_BUDGET, synthesize_feature, synthesize_parallel
from pipeline.fingerprint import resolve_repo_root


@click.command()
@click.option("--db", default=DEFAULT_DB_PATH, show_default=True, help="Path to the graph database")
@click.option("--model", default=DEFAULT_MODEL, show_default=True, help="Claude model for synthesis")
@click.option("--recent", is_flag=True, default=False, help="Synthesize all changes since last run")
@click.argument("scope", required=False)
def synthesize(db: str, model: str, recent: bool, scope: str | None) -> None:
    """Generate feature documentation from a PR, commit range, or recent changes.

    SCOPE can be a PR number (e.g. 42), a commit range (e.g. abc..def),
    or omitted when using --recent.
    """
    # Validate the optional 'synthesis' extra and ANTHROPIC_API_KEY before doing any work

    if not has_extra("synthesis"):
        _fail("synthesize needs the optional 'synthesis' extra.", how_to_add(*EXTRA_PACKAGES["synthesis"]))
    if not os.getenv("ANTHROPIC_API_KEY"):
        _fail("ANTHROPIC_API_KEY not set.", "export ANTHROPIC_API_KEY=..., or use `code-intel docs` for module docs that need no LLM")

    from code_intel.agent.setup import leads_out
    from code_intel.synthesis.index import FEATURES_DIR

    if away := leads_out(Path.cwd(), FEATURES_DIR):  # before a model is paid
        _fail(f"{FEATURES_DIR} is a link that leads out of the repository, to {away}.", "remove that link, or put a folder there")

    # Exactly one of scope or --recent must be provided
    if recent and scope:
        _fail("Provide either SCOPE or --recent, not both.")
    if not recent and not scope:
        _fail("Provide a SCOPE (PR number or commit range) or use --recent.")

    db_path = _validate_db(str(up_to_date(db)))

    scope_str = "recent" if recent else scope
    assert scope_str is not None  # guaranteed by validation above

    from code_intel.db import GraphStore

    # Create IntentStore if Pinecone key available (graceful degradation)
    intent_store = None
    if os.getenv("PINECONE_API_KEY"):
        try:
            from code_intel.intent.store import IntentStore

            intent_store = IntentStore()
        except Exception:  # noqa: BLE001 -- whatever its service answers, the docs are written without it
            click.echo("Warning: IntentStore init failed, continuing without intent data.", err=True)

    repo_path = Path.cwd()
    click.echo(f"Assembling context for scope: {scope_str}")
    adapter = GraphStore(db_path)
    adapter.init_db(read_only=True)
    with for_others(resolve_repo_root(db_path), db_path, "the model is asked") as handed, handed.graph(adapter) as own:
        ctx = assemble_context(own, intent_store, repo_path, scope_str)
    click.echo(f"Assembled context: {len(ctx.changed_symbols)} symbols, {len(ctx.changed_files)} files")

    # Output setup (shared between single and multi-doc paths)
    output_dir = Path(FEATURES_DIR)
    index = FeatureIndex(output_dir)

    feature_store: FeatureStore | None = None
    if os.getenv("PINECONE_API_KEY"):
        try:
            feature_store = FeatureStore()
        except Exception:  # noqa: BLE001 -- the same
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


@click.command("backfill-features")
@click.option("--docs-dir", default="docs/features", show_default=True, help="Path to feature docs directory")
def backfill_features(docs_dir: str) -> None:
    """Rebuild Pinecone + JSON index + _index.md from existing markdown files.

    This is the nuclear option for drift recovery: re-reads all markdown
    files, rebuilds the JSON index, regenerates _index.md, and optionally
    re-upserts all sections to Pinecone.
    """
    from code_intel.agent.setup import leads_out

    docs_path = Path(docs_dir)
    if away := leads_out(Path.cwd(), docs_dir):
        _fail(f"{docs_dir} is a link that leads out of the repository, to {away}.", f"--docs-dir {away}, if you mean that folder")
    if not docs_path.exists():
        _fail(
            f"directory not found: {docs_path}",
            "pass --docs-dir <folder of feature docs>, or write some first with `code-intel synthesize`",
        )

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
            store, pages = FeatureStore(), NamedFiles()  # of a page with an edit that the user hides from git what git holds
            store.delete_namespace()
            click.echo("Cleared Pinecone features namespace")

            upserted = 0
            for md_file in sorted(docs_path.glob("*.md")):
                if md_file.name == "_index.md":
                    continue
                content = (pages.read(md_file) or b"").decode()
                fm, body = parse_frontmatter(content)
                if not fm:
                    continue
                slug = fm.get("slug", md_file.stem)
                sections = _chunk_markdown_sections(str(slug), body, fm)
                if sections:
                    store.upsert_feature(str(slug), sections)
                    upserted += len(sections)

            click.echo(f"Pinecone synced: {upserted} sections upserted")
        except Exception as exc:  # noqa: BLE001 -- the index on the disk is made already
            click.echo(f"Warning: Pinecone sync failed: {exc}", err=True)
    else:
        click.echo("Pinecone sync skipped (PINECONE_API_KEY not set)")
