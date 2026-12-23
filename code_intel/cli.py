"""Click CLI entry point for the code-intelligence toolkit.

Provides subcommands:
  - ``build``: Build the complete code intelligence graph from a repository.
  - ``serve``: Start the MCP server over HTTP (for ngrok tunneling).
  - ``explore``: Serve the graph and open the 3D explorer (code_intel/explorer/command.py).
  - ``synthesize``: Generate feature documentation from PR, commit range, or recent changes.
  - ``backfill-features``: Rebuild Pinecone + JSON index + _index.md from existing markdown.
"""

from __future__ import annotations

import contextlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from code_intel.intent.models import EnrichmentState
    from code_intel.intent.store import IntentStore
    from pipeline.languages import LanguagePlugin
    from pipeline.ts_real_paths import TsSource

import click
import uvicorn

from code_intel.companions.cli import companions
from code_intel.contextpack import pack, plan
from code_intel.explorer.command import register as register_explorer
from code_intel.extras import has_extra
from code_intel.freshness.refresh import inputs_digest, matching_revision, refresh, worktrees_clean
from code_intel.freshness.revisions import BuildLocked, LinkedState, Revision, RevisionStore, resolve_graph
from code_intel.freshness.status import record_update
from code_intel.git_settings import for_reading
from code_intel.graph import KnowledgeGraph, UnreadableGraph
from code_intel.profiling import full_fallback, no_op, profile_build, reused, stage
from code_intel.repo_config import find_config
from code_intel.scip.cli import register as register_scip
from code_intel.synthesis.assembler import assemble_context, split_context_by_directory
from code_intel.synthesis.frontmatter import parse_frontmatter
from code_intel.synthesis.index import FeatureIndex
from code_intel.synthesis.prompts import format_context_for_llm
from code_intel.synthesis.store import FeatureStore, _chunk_markdown_sections, write_feature_doc
from code_intel.synthesis.synthesizer import DEFAULT_MODEL, TOKEN_BUDGET, synthesize_feature, synthesize_parallel
from pipeline.build_memory import build_collection_interval
from pipeline.community import detect_communities
from pipeline.coupling import BuildHistory, detect_coupling
from pipeline.dead_code import detect_dead_code
from pipeline.entry_points import detect_entry_points
from pipeline.fingerprint import (
    BuildManifest,
    create_manifest,
    source_states,
)
from pipeline.git_head import WorktreeStatus, damaged_branch, no_commit_yet, worktree_status
from pipeline.heritage import analyze_heritage
from pipeline.parse_cache import release_build_trees, with_parse_session
from pipeline.process_detector import detect_processes
from pipeline.repo_files import noted, noting_reads, refused
from pipeline.scan import ScanContext, build_scan_context, disabled_languages, left_out, printable, tracked_files
from pipeline.type_analyzer import analyze_types
from pipeline.validation import compute_build_stats
from search.bm25 import build_bm25_index
from search.build import default_source_roots, write_embedding_index, write_search_indexes
from search.local_embed import DEFAULT_MODEL as DEFAULT_EMBED_MODEL
from search.local_embed import MODEL_ENV as EMBED_MODEL_ENV
from search.local_embed import MODELS as EMBED_MODELS
from search.local_embed import load_local_embedder
from search.text_repr import generate_text_representations

DEFAULT_DB_PATH = ".code-intel/graph.db"
DEFAULT_PORT = 8765


def _fail(message: str, next_step: str = "", code: int = 1) -> NoReturn:
    """The CLI's one error style: ``Error: <message>``, then the command or change that fixes it when there is one,
    on stderr; exit with *code*."""
    click.echo(f"Error: {message}", err=True)
    if next_step:
        click.echo(f"  Next: {next_step}", err=True)
    sys.exit(code)


def _validate_db(db: str) -> Path:
    """Resolve ``--db`` to the published revision and check it exists, exit with a helpful message if not."""
    db_path = resolve_graph(db)
    if not db_path.exists():
        _fail(f"no graph at '{db_path}'.", f"build it first: code-intel build --repo <repo> --db {db}")
    return db_path


def _backfill_cross_references(store: IntentStore, enrichment_state: EnrichmentState) -> int:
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


def _semantic_search_off_note() -> str:
    """After a build with no semantic index: why, and the local route that turns it on (no API key, no network).

    Empty when the user turned local embeddings off (CODE_INTEL_EMBED_MODEL=off): they chose it, so no note.
    The checks are the ones ``load_local_embedder`` makes, without loading anything.
    """
    name = os.environ.get(EMBED_MODEL_ENV, DEFAULT_EMBED_MODEL)
    if name.lower() in ("", "none", "off"):
        return ""
    if name not in EMBED_MODELS:
        why, step = f"{EMBED_MODEL_ENV}={name!r} is not a supported model", "code-intel models list"
    elif importlib.util.find_spec("fastembed") is None:
        why, step = "the local embedding library is not installed", "pip install 'fastembed>=0.10,<0.11' && code-intel models pull"
    else:
        why, step = f"the model {name} is not downloaded", "code-intel models pull"
    return f"  Semantic search is off: {why} (BM25 and exact-name search work without it).\n  Next: {step}"


def _semantic_search_step(
    text_reprs: dict[str, str], output_dir: Path, local_embedder: object | None, log: Callable[[str], None]
) -> None:
    """A full build's semantic search: the Gemini index when it is configured. When neither it nor a local model
    indexed the symbols, one note that says what is missing and the command that turns it on."""
    if not write_embedding_index(text_reprs, output_dir, log) and local_embedder is None and (note := _semantic_search_off_note()):
        click.echo(note, err=True)


def _build_json(mode: str, revision: Revision | None, elapsed: float, db: str, state_dir: Path) -> str:
    """``build --json``: what was published (or found current) and its size, read from that revision's manifest.
    One shape for every mode, so a script reads the same keys after a full, an incremental or a no-op build."""
    folder = revision.path if revision else state_dir
    manifest = BuildManifest.load(folder)
    return json.dumps({
        "mode": mode, "revision": revision.rev if revision else None, "elapsed_s": round(elapsed, 2), "db": db,
        "nodes": getattr(manifest, "node_count", None), "edges": getattr(manifest, "edge_count", None),
    }, indent=2)


def _disabled_languages(plugins, no_language: tuple[str, ...], scan: ScanContext) -> set[str]:
    """Languages switched off by --no-language, [languages] disabled, or left out of [languages] enabled."""
    try:
        return disabled_languages(scan, {p.id for p in plugins}, no_language)
    except ValueError as exc:
        _fail(str(exc), "`code-intel languages` lists the plug-ins and whether each grammar is installed")


def _ts_source(
    repo_path: Path, frontend: str, plugins: list[LanguagePlugin], disabled: set[str], scan: ScanContext,
) -> tuple[TsSource, ScanContext]:
    """Where this build reads TS/JS (``pipeline.ts_real_paths``), and the scan to read it with: a repository's own
    TS/JS follows the repository's patterns."""
    from pipeline.ts_real_paths import ts_source

    if frontend:
        click.echo("Warning: --frontend is deprecated: build --repo builds a repository's TS/JS at its own paths; for "
                   "a frontend in another repository, list both under [[repos]] (docs/configuration.md)", err=True)
    return ts_source(repo_path, Path(frontend) if frontend else None, plugins, disabled, scan)


@click.group()
@click.pass_context
def cli(ctx: click.Context) -> None:
    """Code Intelligence CLI."""
    ctx.with_resource(for_reading())


def _register_advanced_commands() -> None:
    """Advanced graph tools (trace, span, ...) register themselves: code_intel/advanced/cli.py."""
    from code_intel.advanced.cli import register_cli

    register_cli(cli)


_register_advanced_commands()


@cli.command()
@click.option("--repo", default=".", show_default=True, help="Repository root path")
@click.option("--db", default=DEFAULT_DB_PATH, show_default=True, help="Output KuzuDB path")
@click.option("--verbose", is_flag=True, default=False, help="Show progress for each stage")
@click.option("--enrich", is_flag=True, default=False, help="Run Notion + Linear enrichment after graph build")
@click.option("--full-enrichment", is_flag=True, default=False, help="Force complete re-enrichment (ignore incremental state)")
@click.option("--incremental", is_flag=True, default=False, help="Incremental build from last manifest")
@click.option(
    "--frontend",
    default="",
    show_default=False,
    required=False,
    help="Deprecated: a sibling repository whose TypeScript/JavaScript is built under frontend/. --repo builds its own TS/JS at its real paths.",
)
@click.option("--exclude", "exclude", multiple=True, help="Path pattern to leave out (repeatable): 'vendor/', '**/migrations/**', '*_pb2.py'")
@click.option("--exclude-file", type=click.Path(exists=True, dir_okay=False, path_type=Path), help="File of exclude patterns, one per line")
@click.option("--config", "config", type=click.Path(exists=True, dir_okay=False, path_type=Path), help="Config file (default: <repo>/.code-intel.toml if present)")
@click.option("--no-language", "no_language", multiple=True, metavar="ID", help="Skip a language plug-in (repeatable); see `code-intel languages`")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print a JSON summary (progress goes to stderr)")
@profile_build  # times the whole publication: lock, stage, build, publish
def build(
    repo: str,
    db: str,
    verbose: bool,
    enrich: bool,
    full_enrichment: bool,
    incremental: bool,
    frontend: str,
    exclude: tuple[str, ...] = (),
    exclude_file: Path | None = None,
    config: Path | None = None,
    no_language: tuple[str, ...] = (),
    as_json: bool = False,
) -> None:
    """Build the code graph of a repository into .code-intel/ (or --db): parse, resolve, analyse, index.

    Each build writes a new revision under <db dir>/graphs/ and publishes it atomically
    (<db dir>/CURRENT), so servers that have the graph open keep serving the previous
    revision instead of blocking the build. One build runs at a time per state directory.
    """
    from pipeline.languages import load_plugins

    repo_path = Path(repo).resolve()
    # Fail before any state is created when --repo can be nothing we build. A folder with a config may list [[repos]]
    # and need not be a repository itself; _build_into decides once the config is read.
    if not (config or find_config(repo_path)):
        initial = _require_git_repo(repo_path)
        _disabled_languages(load_plugins(), no_language, ScanContext())  # a wrong name is an error with or without files
        if not initial or not initial.head:
            require_files(repo_path)
    else:
        initial = worktree_status(repo_path) if incremental else None
    store = RevisionStore(Path(db).parent)
    started = time.perf_counter()
    # With --json, stdout carries only the summary: every progress line the build prints goes to stderr.
    with contextlib.redirect_stdout(sys.stderr) if as_json else contextlib.nullcontext():
        mode, revision = _publish_build(repo_path, store, started, repo, db, verbose, enrich, full_enrichment, incremental,
                                        frontend, exclude, exclude_file, config, no_language, initial)
    if as_json:
        click.echo(_build_json(mode, revision, time.perf_counter() - started, db, store.state_dir))


def _require_git_repo(repo_path: Path) -> WorktreeStatus | None:
    """Stop with the next step when *repo_path* is not a git checkout: the walker indexes the files git tracks."""
    if not (repo_path / ".git").exists():
        _fail(f"{repo_path} is not a git repository (code-intel indexes the files git tracks).",
              "pass --repo <path to a git checkout>, or run `git init && git add -A` there first")
    status = worktree_status(repo_path)
    if not status or not status.head:
        _require_readable_branch(repo_path)
    return status


def _require_readable_branch(repo_path: Path) -> None:
    if damage := damaged_branch(repo_path):
        _fail(f"git cannot read the current branch of {repo_path}: {damage}", "repair the branch, or check out another one")


def require_files(repo_path: Path) -> None:
    """Stop when git holds nothing to index yet in a repository without a commit."""
    if no_commit_yet(repo_path) and not tracked_files(repo_path):
        _fail(f"git tracks no file in {repo_path} yet (code-intel indexes the files git tracks).", "run `git add -A` there first")


def _publish_build(
    repo_path: Path, store: RevisionStore, started: float, repo: str, db: str, verbose: bool, enrich: bool,
    full_enrichment: bool, incremental: bool, frontend: str, exclude: tuple[str, ...], exclude_file: Path | None,
    config: Path | None, no_language: tuple[str, ...], initial: WorktreeStatus | None,
) -> tuple[str, Revision | None]:
    """Build into a staging revision and publish it, or find a stored one that serves. Returns the build's mode
    (full, incremental, current, or reuse: a kept revision published again) and the revision now published."""
    served = (_stored_graph_serves(store, repo_path, frontend, exclude, exclude_file, config, no_language, verbose, initial)
              if incremental else None)
    if served is not None:
        return served
    bootstrap = store.input_dir() is None  # nothing was queryable before this build
    try:
        with store.lock():
            # The revision lock protects our output, not the user's checkout. Never publish an earlier
            # history window under a new commit, even if the commits have identical trees.
            retried = False
            while True:
                staging = store.stage(seed_from=store.input_dir())
                try:
                    went_incremental, history = _build_into(
                        repo, str(staging / Path(db).name), verbose, enrich, full_enrichment, incremental, frontend,
                        exclude, exclude_file, config, no_language,
                    )
                    manifest = BuildManifest.load(staging)
                    sha = manifest.be_commit_sha if manifest else ""
                    if history and history.head != sha:
                        # Never repeat a build that may already have made external requests.
                        from search.embeddings import embeddings_configured  # optional cloud integration

                        if retried or enrich or embeddings_configured():
                            _fail("HEAD changed during the build", "run the build on a stable checkout")
                        retried = True
                        store.discard(staging)
                        continue
                    revision = store.publish(staging, sha)
                    break
                except BaseException:
                    store.discard(staging)
                    raise
            record_update(store.state_dir, repo_path, revision.rev, revision.sha, time.perf_counter() - started,
                          incremental=went_incremental, update=not bootstrap, committed=history.committed if history else None)
            store.gc()
    except BuildLocked as exc:
        _fail(f"{exc}.", "try again when it finishes", code=3)
    except LinkedState as exc:
        _fail(f"{exc}.", "remove the link, or name the folder to use with --db")
    click.echo(f"Published revision {revision.rev}")
    return ("incremental" if went_incremental else "full"), revision


def _stored_graph_serves(
    store: RevisionStore, repo_path: Path, frontend: str, exclude: tuple[str, ...], exclude_file: Path | None,
    config: Path | None, no_language: tuple[str, ...], verbose: bool, initial: WorktreeStatus | None,
) -> tuple[str, Revision | None] | None:
    """When a stored graph already is this build's result: the mode and revision ``_publish_build`` reports; else None.

    The published graph means nothing to do (mode "current"). A kept older revision (a switch back to a commit built
    before) is published again (mode "reuse", as --profile names it): CURRENT points at it, which takes milliseconds
    instead of a build.
    """
    started = time.perf_counter()
    match = matching_revision(repo_path, store.reuse_order(), frontend, exclude, exclude_file, config, no_language, initial)
    if match is None:
        return None
    if match == store.input_dir():
        no_op()  # --profile reports mode "noop"
        if verbose:
            click.echo("  [  0.0s] Nothing changed since the last build (same commit, inputs and clean worktree) -- graph kept")
            click.echo("  [  0.0s] Incremental build complete")
        current = store.current()
        click.echo(f"Graph is current (revision {match.name}); nothing to build")
        return "current", current
    manifest = BuildManifest.load(match)
    try:
        with store.lock():
            # A concurrent build may have removed it, or the checkout may have moved before the lock.
            if not match.is_dir() or worktree_status(repo_path) != initial:
                return None
            revision = store.republish(match, manifest.be_commit_sha if manifest else "")
    except (BuildLocked, LinkedState):
        return None  # the build path reports it
    reused()  # --profile reports mode "reuse"
    # Not an update for the SLO: this commit was built, and its commit -> queryable recorded, the first time.
    record_update(store.state_dir, repo_path, revision.rev, revision.sha, time.perf_counter() - started,
                  incremental=True, update=False)
    if verbose:
        click.echo(f"  [  0.0s] Revision {revision.rev} was built for this commit and these inputs -- published again")
        # Like the no-op path above: every --incremental build that did not fall back ends its verbose log with this
        # line, and scripts read it (the differential replay requires it at every step).
        click.echo("  [  0.0s] Incremental build complete")
    click.echo(f"Published revision {revision.rev} again; nothing to build")
    return "reuse", revision


@build_collection_interval()
@noting_reads
@with_parse_session  # each file is tree-sitter-parsed once per build, shared by all stages
def _build_into(
    repo: str,
    db: str,
    verbose: bool,
    enrich: bool,
    full_enrichment: bool,
    incremental: bool,
    frontend: str,
    exclude: tuple[str, ...] = (),
    exclude_file: Path | None = None,
    config: Path | None = None,
    no_language: tuple[str, ...] = (),
) -> tuple[bool, BuildHistory | None]:
    """Build in staging. Return whether the build was incremental and the history it observed."""
    repo_path = Path(repo).resolve()
    from code_intel.repo_config import ConfigError
    from pipeline.languages import load_plugins

    try:
        scan = build_scan_context(repo_path, exclude, exclude_file, config)
    except ConfigError as exc:
        _fail(str(exc))
    noted().scanner = scan.scanner
    plugins = load_plugins()
    disabled = _disabled_languages(plugins, no_language, scan)
    if len(scan.config.repos) > 1:  # [[repos]]: --repo names the folder that holds the config, not a repository
        from code_intel.workspace_build import build_workspace

        build_workspace(scan, repo_path, Path(db), plugins=plugins, disabled=disabled, frontend=frontend,
                        incremental=incremental, enrich=enrich, verbose=verbose)
        return False, None  # several repositories always build in full
    status = _require_git_repo(repo_path)
    if not status or not status.head:
        require_files(repo_path)
    history = BuildHistory(status.head) if status and status.head else None

    db_path = Path(db)
    output_dir = db_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)

    ts, scan = _ts_source(repo_path, frontend, plugins, disabled, scan)
    frontend_root = ts.frontend  # the deprecated --frontend tree: its TS/JS stays under frontend/
    if frontend_root and frontend_root.exists():
        _require_readable_branch(frontend_root)
        require_files(frontend_root)

    def _say_what_was_left_out() -> None:  # at the end: only the stages know which project files they asked for
        if not_read := left_out([repo_path, frontend_root], verbose, refused()):
            click.echo(f"  {not_read}")

    # ── Incremental build (Phase 46) ──
    digest: str | None = inputs_digest(scan, frontend_root, no_language)
    if not worktrees_clean(status, frontend_root):
        digest = None  # a graph read from uncommitted edits is never the base of a no-op

    incremental_succeeded = False
    if incremental:
        start_inc = time.time()

        if verbose:
            logging.basicConfig(level=logging.INFO, format="  [%(name)s] %(message)s")

        def _log_inc(msg: str) -> None:
            if verbose:
                elapsed = time.time() - start_inc
                click.echo(printable(f"  [{elapsed:5.1f}s] {msg}"))

        try:
            fallback = refresh(repo_path, db_path, frontend_root, _log_inc, scan, digest, disabled, ts=ts, history=history)
            if fallback is not None:
                _log_inc(f"{fallback.reason} -- falling back to full build")
            incremental_succeeded = fallback is None
        except Exception as exc:
            click.echo(printable(f"  Incremental build failed ({exc}), falling back to full build"))

    if incremental_succeeded:
        _say_what_was_left_out()
        return True, history

    if incremental:
        full_fallback()
    source_states(scan, repo_path, frontend_root, ts.real_paths, noted())  # taken now, before anything is parsed
    stage("initialize_db")
    start = time.time()

    if verbose:
        logging.basicConfig(level=logging.INFO, format="  [%(name)s] %(message)s")

    def _log(msg: str) -> None:
        if verbose:
            elapsed = time.time() - start
            click.echo(printable(f"  [{elapsed:5.1f}s] {msg}"))

    # Initialize KuzuDB (clean build)
    from code_intel.db import KuzuAdapter

    adapter = KuzuAdapter(db_path)
    adapter.drop_and_recreate()

    # ── Languages: skeleton, then parse → imports → calls for every (repository, plug-in) ──
    from pipeline.build import legacy_plans

    try:
        plans = legacy_plans(repo_path, ts.root, plugins, disabled=disabled, scan=scan, log=_log)
    except ValueError as exc:
        _fail(str(exc))
    if len(plans) == 1:
        _log("No TypeScript/JavaScript to parse")
    lang_build = ts.build_languages(plans)
    graph, symbol_table = lang_build.graph, lang_build.symtab
    if ts.root is not None and ts.sources.left_out:
        click.echo(f"  Left out {len(ts.sources.left_out)} TypeScript/JavaScript file(s): {ts.sources.summary()}")
        for path, why in sorted(ts.sources.left_out.items()):
            _log(f"  left out {path}: {why}")
    for side, counts in scan.excluded().items():
        click.echo(f"  Excluded {sum(counts.values())} {side} file(s) by pattern: " + ", ".join(f"{p} ({n})" for p, n in counts.items()))

    # ── Entry points (Phase 17+18) ──
    _log("Detecting entry points...")
    stage("entry_points")
    graph = detect_entry_points(graph, repo_path, frontend_root=frontend_root)

    # -- API client mapping (v1.2 Phase 40) --
    if ts.root and ts.root.exists():
        _log("Mapping API clients...")
        stage("api_clients")
        graph = ts.map_api_clients(graph)
        _log(f"API clients mapped, {graph.node_count} nodes, {graph.edge_count} edges")

    # ── Analysis stages (Phases 6-10) ──
    _log("Analyzing heritage...")
    stage("heritage")
    graph = analyze_heritage(graph, symbol_table, repo_path)

    _log("Analyzing types...")
    stage("types")
    graph = analyze_types(graph, symbol_table, repo_path)
    release_build_trees()

    _log("Detecting communities...")
    stage("layer2_prep")
    graph.canonicalize_order(normalize=True)  # same Leiden input as an incremental build of the same content
    stage("communities")
    graph = detect_communities(graph, repo_path)

    _log("Detecting processes...")
    stage("processes")
    graph = detect_processes(graph, repo_path)

    _log("Detecting dead code...")
    stage("dead_code")
    graph = detect_dead_code(graph, repo_path)

    _log("Analyzing change coupling...")
    stage("coupling")
    graph = detect_coupling(graph, repo_path, history=history)

    # The summary, the pickle and the DB all describe the stored graph: drop what the
    # DB would not store (dangling and duplicate edges) before counting.
    stage("storage_prep")
    dangling, duplicates, externals = graph.normalize_for_storage()
    _log(f"Not stored: {dangling} dangling and {duplicates} duplicate edges, {externals} unreferenced externals")

    build_stats = compute_build_stats(graph)

    # ── Persist graph to KuzuDB ──
    _log("Saving to KuzuDB...")
    stage("database")
    adapter.bulk_load(graph)
    if not enrich:
        # Only enrichment queries the database again. Release its native buffers
        # before pickle and search allocate their own graph-sized structures.
        adapter.close()

    # ── Serialize pickle for incremental builds (Phase 46) ──
    pickle_path = output_dir / "graph.pickle"
    _log("Serializing graph pickle...")
    stage("serialize")
    pickle_checksum = KnowledgeGraph.serialize(graph, symbol_table, pickle_path)

    # ── Search indexes (Phase 11) ──
    _log("Building text representations...")
    stage("search_text")
    text_reprs = generate_text_representations(graph)

    _log("Building BM25 + symbol indexes...")
    stage("search_index")
    # Loaded here rather than passed as "auto" (which does the same load inside), so the build knows whether
    # semantic search is on and can say how to turn it on when it is not.
    local_embedder = load_local_embedder()
    write_search_indexes(graph, output_dir, text_reprs, build_bm25=build_bm25_index,
        source_roots=default_source_roots(repo_path, frontend_root), embedder=local_embedder,
    )

    stage("embeddings")
    _semantic_search_step(text_reprs, output_dir, local_embedder, _log)

    # ── Intent enrichment (Phase 14 + 21, gated on --enrich) ──
    if enrich:
        stage("enrichment")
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
    nodes_breakdown = "".join(
        f"    {kind}: {count}\n" for kind, count in sorted(build_stats["nodes_by_kind"].items())
    )
    edges_breakdown = "".join(
        f"    {etype}: {count}\n" for etype, count in sorted(build_stats["edges_by_type"].items())
    )
    click.echo(
        f"\nBuild complete in {elapsed:.1f}s\n"
        f"  Nodes: {graph.node_count}\n"
        f"  Edges: {graph.edge_count}\n"
        f"  Database: {db_path}\n"
        f"  BM25 index: {output_dir / 'bm25_index.json'}\n"
        f"  Text reprs: {output_dir / 'text_representations.json'}\n"
        f"\n"
        f"  Nodes by kind:\n"
        + nodes_breakdown
        + "  Edges by type:\n"
        + edges_breakdown.rstrip("\n")
    )

    # ── Write build manifest (Phase 44) ──
    _log("Writing build manifest...")
    stage("manifest")
    manifest_out = create_manifest(
        be_repo=repo_path,
        fe_repo=frontend_root,
        graph_node_count=graph.node_count,
        graph_edge_count=graph.edge_count,
        symbol_table=symbol_table,
    )
    manifest_out.pickle_checksum = pickle_checksum
    manifest_out.path_filter = scan.fingerprint()
    manifest_out.languages_off = sorted(disabled)
    manifest_out.inputs_digest = digest
    manifest_out.looked_for = noted()
    manifest_out.read_files = source_states(scan, repo_path, frontend_root, ts.real_paths, noted())
    manifest_out.ts_at_real_paths = ts.real_paths
    manifest_out.excluded = scan.excluded()
    manifest_out.save(output_dir)
    _log(f"Manifest saved: {output_dir / 'manifest.json'}")
    _say_what_was_left_out()
    return False, history


_LOOPBACK_BINDS = frozenset({"127.0.0.1", "localhost", "::1"})


@cli.command()
@click.option("--port", default=DEFAULT_PORT, show_default=True, help="Port to listen on")
@click.option("--host", default="127.0.0.1", show_default=True, help="Address to bind; widen (e.g. 0.0.0.0) explicitly")
@click.option("--db", envvar="CODE_INTEL_DB", default=DEFAULT_DB_PATH, show_default=True, help="Path to KuzuDB database (env CODE_INTEL_DB)")
@click.option("--repo", envvar="CODE_INTEL_REPO", default=None, help="Repository the graph was built from (env CODE_INTEL_REPO; default: recorded at build time)")
@click.option("--token", envvar="CODE_INTEL_TOKEN", default=None, help="Require 'Authorization: Bearer <token>' (env CODE_INTEL_TOKEN)")
@click.option("--allowed-host", "allowed_hosts", multiple=True, help="Extra Host header name to accept (repeatable)")
@click.option("--cors-origin", "cors_origins", multiple=True, help="Browser origin allowed by CORS (repeatable; default none)")
@click.option(
    "--review-context", envvar="CODE_INTEL_REVIEW_CONTEXT", default=None, type=click.Path(exists=True, dir_okay=False),
    help="A change's `code-intel review-context --all --format json`: every reply puts the places it flagged first, "
    "and the review_context tool answers from it (env CODE_INTEL_REVIEW_CONTEXT)",
)
@click.option("--verbose", is_flag=True, default=False, help="Show full request/response logging")
def serve(
    port: int, host: str, db: str, repo: str | None, token: str | None, allowed_hosts: tuple[str, ...],
    cors_origins: tuple[str, ...], review_context: str | None, verbose: bool,
) -> None:
    """Start the MCP server over HTTP (JSON-RPC transport), on localhost unless --host says otherwise."""
    # Imported here: fastapi + mcp cost ~0.35-1 s at import, which every other command would pay.
    from code_intel.explorer.app import create_serve_app

    db_path = _validate_db(db)
    logging.basicConfig(level=logging.DEBUG if verbose else logging.WARNING)
    if review_context:  # read by every revision the server loads (code_intel.mcp.flagged)
        os.environ["CODE_INTEL_REVIEW_CONTEXT"] = str(Path(review_context).resolve())

    shown = "localhost" if host in _LOOPBACK_BINDS else host
    click.echo(
        f"Starting code-intel MCP server on {host}:{port}...\n"
        f"  DB:           {db_path}\n"
        f"  MCP endpoint: http://{shown}:{port}/mcp\n"
        f"  Health:       http://{shown}:{port}/health\n"
        "Press Ctrl+C to stop. Graphs published by `code-intel build` are picked up without a restart."
    )
    if host not in _LOOPBACK_BINDS:
        click.echo(
            f"WARNING: listening on {host}, not only this machine."
            + ("" if token else " No --token is set: anyone who can reach this port can read the code graph.")
            + " Clients must send a Host header named by --host or --allowed-host.",
            err=True,
        )

    app = create_serve_app(
        Path(db), verbose=verbose, host=host, allowed_hosts=allowed_hosts, cors_origins=cors_origins, token=token,
        repo_path=repo,
    )  # follows the published revision (hot reload)
    uvicorn.run(app, host=host, port=port, log_level="debug" if verbose else "warning")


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
    # Validate the optional 'synthesis' extra and ANTHROPIC_API_KEY before doing any work

    if not has_extra("synthesis"):
        _fail("synthesize needs the optional 'synthesis' extra.", "pip install 'code-intel[synthesis]'")
    if not os.getenv("ANTHROPIC_API_KEY"):
        _fail("ANTHROPIC_API_KEY not set.",
              "export ANTHROPIC_API_KEY=..., or use `code-intel docs` for module docs that need no LLM")

    from code_intel.agent.setup import leads_out
    from code_intel.synthesis.index import FEATURES_DIR

    if away := leads_out(Path.cwd(), FEATURES_DIR):  # before a model is paid
        _fail(f"{FEATURES_DIR} is a link that leads out of the repository, to {away}.", "remove that link, or put a folder there")

    # Exactly one of scope or --recent must be provided
    if recent and scope:
        _fail("Provide either SCOPE or --recent, not both.")
    if not recent and not scope:
        _fail("Provide a SCOPE (PR number or commit range) or use --recent.")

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
    output_dir = Path(FEATURES_DIR)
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
    from code_intel.agent.setup import leads_out

    docs_path = Path(docs_dir)
    if away := leads_out(Path.cwd(), docs_dir):
        _fail(f"{docs_dir} is a link that leads out of the repository, to {away}.", f"--docs-dir {away}, if you mean that folder")
    if not docs_path.exists():
        _fail(f"directory not found: {docs_path}",
              "pass --docs-dir <folder of feature docs>, or write some first with `code-intel synthesize`")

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
                fm, body = parse_frontmatter(content)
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


@cli.command()
@click.option("--db", default=DEFAULT_DB_PATH, show_default=True, help="Graph to check (its graph.pickle is read)")
@click.option("--baseline", default=None, help="Optional reference graph of the same commit (e.g. a full build)")
@click.option("--repo", default=None, help="Optional repo root: File nodes must be tracked at its HEAD")
@click.option("--tolerance", default=0.10, show_default=True, help="Count-band tolerance against --baseline")
@click.option("--frontend", default=None, help="Optional frontend repo root, mounted at frontend/ (with --repo)")
@click.option(
    "--strict",
    is_flag=True,
    default=False,
    help="Exact comparison with --baseline: Layer-1 nodes, key attributes, edges and coupling must match; "
    "Layer-2 differences are reported, not failed",
)
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the result as JSON")
def check(
    db: str, baseline: str | None, repo: str | None, tolerance: float, frontend: str | None = None, strict: bool = False,
    as_json: bool = False,
) -> None:
    """Check graph invariants; exit 1 on any violation."""

    from pipeline.invariants import check_invariants, layer2_report, search_ghosts, strict_violations

    if strict and not baseline:
        _fail("--strict needs --baseline.", "pass --baseline <graph.db of a full build of the same commit>", code=2)

    def _load(path: str) -> KnowledgeGraph:
        pickle_path = resolve_graph(path).parent / "graph.pickle"
        if not pickle_path.exists():
            _fail(f"{pickle_path} not found.", f"build the graph first: code-intel build --repo <repo> --db {path}", code=2)
        try:
            graph, _ = KnowledgeGraph.deserialize(pickle_path)
        except UnreadableGraph as exc:
            _fail(f"{pickle_path} cannot be read: {exc}.", f"build the graph again: code-intel build --repo <repo> --db {path}", code=2)
        return graph

    graph = _load(db)
    base = _load(baseline) if baseline else None
    tracked = None
    if repo:
        out = subprocess.run(["git", "ls-files"], cwd=repo, capture_output=True, text=True, check=True).stdout
        tracked = set(out.splitlines())
        if frontend:
            out = subprocess.run(["git", "ls-files"], cwd=frontend, capture_output=True, text=True, check=True).stdout
            tracked |= {f"frontend/{p}" for p in out.splitlines()}
    violations = check_invariants(graph, baseline=base, tracked_files=tracked, tolerance=tolerance)
    ghosts = search_ghosts(graph, resolve_graph(db).parent)
    if ghosts:
        violations.append(ghosts)
    layer2: dict[str, tuple[int, int]] = {}
    if strict and base is not None:
        violations += strict_violations(graph, base)
        layer2 = layer2_report(graph, base)
    _report_check(violations, layer2, strict, graph, as_json)


def _report_check(
    violations: list[Any], layer2: dict[str, tuple[int, int]], strict: bool, graph: KnowledgeGraph, as_json: bool
) -> NoReturn:
    """Print check's result and exit 1 on any violation. As lines: INFO for each Layer-2 difference (reported, not
    failed), FAIL for each violation, then the count. With --json, the same facts as one object on stdout."""
    if as_json:
        click.echo(json.dumps({"ok": not violations, "strict": strict, "violations": [str(v) for v in violations],
                               "layer2": {k: {"graph": have, "baseline": want} for k, (have, want) in layer2.items()},
                               "nodes": graph.node_count, "edges": graph.edge_count}, indent=2, default=str))
    else:
        for key, (have, want) in layer2.items():
            click.echo(f"INFO layer2 {key}: {have} vs baseline {want}")
        for v in violations:
            click.echo(f"FAIL {v}")
        mode = " (strict)" if strict else ""
        click.echo(f"{len(violations)} violations{mode} ({graph.node_count} nodes, {graph.edge_count} edges)")
    sys.exit(1 if violations else 0)


@cli.command()
@click.option("--repo", default=".", show_default=True, help="Repository root the graph was built from")
@click.option("--db", default=None, help="Graph to document (default: <repo>/.code-intel/graph.db)")
@click.option("--out", default="docs/code-intel", show_default=True, help="Output folder, relative to --repo unless absolute")
@click.option("--module", "modules", multiple=True, metavar="PATH", help="Only this folder and its subfolders (repeatable)")
@click.option("--include-tests", is_flag=True, default=False, help="Also write pages for test folders")
@click.option("--no-git", is_flag=True, default=False, help="Leave out owners and recent changes (no git log)")
@click.option("--frontend", default="", help="Frontend repo root the graph mounted at frontend/ (for its docstrings and history)")
@click.option("--dry-run", is_flag=True, default=False, help="List the pages that would be added, changed or removed; write nothing")
@click.option("--check", is_flag=True, default=False, help="Like --dry-run, but exit 1 when the pages on disk are out of date (for CI)")
@click.option("--json", "as_json", is_flag=True, default=False, help="Print the result as JSON")
def docs(
    repo: str, db: str | None, out: str, modules: tuple[str, ...], include_tests: bool, no_git: bool, frontend: str,
    dry_run: bool, check: bool, as_json: bool,
) -> None:
    """Write Markdown docs for the indexed repo: one page per module plus an index. No LLM, no network.

    Each module page has the module's purpose (its docstring), entry points, public API, key types, most-called
    functions, a Mermaid call map, dependencies, tests, dead code, change coupling, owners and recent commits.
    A docs.json next to the pages lists every fact they state, for `eval/docs_facts.py` to check.

    Every page is regenerated in memory and only the ones that differ are written, so a rerun on an unchanged repo
    writes nothing. `--dry-run` lists what would change; `--check` also exits 1 when something would.
    """
    from code_intel.agent.setup import leads_out
    from code_intel.synthesis.module_docs import DocsOptions, LinkedFolder, generate_docs, load_graph

    repo_path = Path(repo).resolve()
    db_path = resolve_graph(Path(db) if db else repo_path / DEFAULT_DB_PATH)
    if not (db_path.parent / "graph.pickle").exists():
        _fail(f"no graph at {db_path.parent / 'graph.pickle'}.", f"build it first: code-intel build --repo {repo} --db {db_path}")
    out_dir = (Path(out) if Path(out).is_absolute() else repo_path / out).resolve()
    if leads_out(repo_path, out):
        _fail(f"{out} is a link that leads out of the repository, to {out_dir}.", f"code-intel docs --repo {repo} --out {out_dir}, if you want the pages there")
    opts = DocsOptions(
        include_tests=include_tests, git=not no_git, only=modules, frontend_root=Path(frontend).resolve() if frontend else None,
        dry_run=dry_run or check,
    )
    try:
        graph = load_graph(db_path)
    except UnreadableGraph as exc:
        _fail(f"{db_path.parent / 'graph.pickle'} cannot be read: {exc}.", f"build it again: code-intel build --repo {repo} --db {db_path}")
    try:
        result = generate_docs(graph, repo_path, out_dir, opts)
    except LinkedFolder as exc:
        _fail(f"{exc} is a link, and its pages would go where it leads.", "remove that link, or pass another --out")
    if as_json:
        data = result.to_json()
        # page paths are relative to the output folder; out_rel joins them to repo-relative links (a PR comment's)
        data["out_rel"] = os.path.relpath(out_dir, repo_path) if out_dir.is_relative_to(repo_path) else None
        click.echo(json.dumps(data, indent=2))
        sys.exit(1 if check and result.stale else 0)
    if not result.pages[1:]:
        click.echo("  No module pages: no source files matched (check --module, or pass --include-tests).", err=True)
    if opts.dry_run:
        verb = "would be"
        if not result.stale:
            click.echo(f"Up to date: {len(result.pages)} pages in {out_dir}")
            return
    else:
        verb = "were"
        facts = sum(len(p.facts) for p in result.pages)
        click.echo(f"Wrote {len(result.added) + len(result.changed)} of {len(result.pages)} pages ({len(result.pages) - 1} modules + index) to {out_dir}")
        click.echo(f"  Index:    {out_dir / 'index.md'}")
        click.echo(f"  Facts:    {result.manifest_path} ({facts} checkable facts)")
    unchanged = len(result.pages) - len(result.added) - len(result.changed)
    click.echo(f"  {len(result.added)} {verb} added, {len(result.changed)} changed, {len(result.removed)} removed; {unchanged} unchanged")
    if opts.dry_run:
        for label, rels in (("added", result.added), ("changed", result.changed), ("removed", result.removed)):
            for rel in rels:
                click.echo(f"    {label:8s}{rel}")
    if check and result.stale:
        _fail(f"the docs in {out_dir} are out of date.", f"code-intel docs --repo {repo} --out {out}")


@cli.command()
@click.option("--json", "as_json", is_flag=True, default=False, help="Machine-readable output")
def languages(as_json: bool) -> None:
    """List the language plug-ins: id, extensions, maturity, whether the grammar is installed, where it comes from."""
    import json as _json

    from pipeline.languages import discover

    rows = []
    for info in discover():
        p = info.plugin
        rows.append({
            "id": info.id,
            "name": getattr(p, "display_name", "") if p else "",
            "extensions": sorted(p.extensions) if p else [],
            "maturity": getattr(p, "maturity", "") if p else "",
            "available": bool(p and p.available()),
            "source": info.source,
            "error": info.error,
        })
    if as_json:
        click.echo(_json.dumps(rows, indent=2))
        return
    for r in rows:
        state = "ok" if r["available"] else ("error: " + r["error"] if r["error"] else "grammar not installed")
        click.echo(f"{r['id']:12s} {r['maturity'] or '-':3s} {' '.join(r['extensions']) or '-':40s} {state:22s} {r['source']}")

cli.add_command(__import__("code_intel.agent.setup_cli", fromlist=["setup"]).setup)  # `code-intel setup`

def _register_graph_commands() -> None:
    """Add the commands for people (impact, callers, where, dead, diff-impact, pr, prepush): cli_graph/commands.py.

    In a function so the import sits after every @cli.command without an E402 noqa, and so those modules load
    only once the core CLI exists (they import nothing from here).
    """
    from code_intel.cli_graph.commands import register

    register(cli)


_register_graph_commands()
cli.add_command(companions)
# `explore` lives in code_intel/explorer/command.py, next to the page it serves.
register_explorer(cli)


def _register_review_command() -> None:
    """Add ``code-intel review`` (the code-review engine): code_intel/review/cli.py. Its code lives in its own
    package, so feature work there never edits this file."""
    from code_intel.review.cli import register

    register(cli)


_register_review_command()
register_scip(cli)  # `build --scip`: precise mode (code_intel/scip/cli.py)
cli.add_command(pack)
cli.add_command(plan)


def _register_embed_commands() -> None:
    """Add `code-intel models` (local embedding models): code_intel/cli_embed.py."""
    from code_intel.cli_embed import register

    register(cli)


_register_embed_commands()


def _register_freshness_commands() -> None:
    """Add `status` (how fresh the graph is; the SLO check): freshness/commands.py. Same pattern as above."""
    from code_intel.freshness.commands import register_cli

    register_cli(cli)


_register_freshness_commands()


def _register_skills_commands() -> None:
    """Add `code-intel sites` and `code-intel setup --skills` (the agent skill pack): code_intel/skills/cli.py."""
    from code_intel.skills.cli import register

    register(cli)


_register_skills_commands()

if __name__ == "__main__":
    cli()
