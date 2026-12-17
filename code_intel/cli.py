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
import hashlib
import importlib.util
import json
import logging
import os
import subprocess
import sys
import time
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

if TYPE_CHECKING:
    from code_intel.intent.models import EnrichmentState
    from code_intel.intent.store import IntentStore

import click
import uvicorn

from code_intel.companions.cli import companions
from code_intel.constants import EdgeType, NodeKind
from code_intel.contextpack import pack, plan
from code_intel.explorer.command import register as register_explorer
from code_intel.extras import has_extra
from code_intel.freshness.delta import compute_storage_delta, storage_fingerprint
from code_intel.freshness.revisions import BuildLocked, Revision, RevisionStore, resolve_graph
from code_intel.freshness.status import record_update
from code_intel.graph import KnowledgeGraph
from code_intel.profiling import full_fallback, no_op, profile_build, stage
from code_intel.repo_config import find_config
from code_intel.scip.cli import register as register_scip
from code_intel.synthesis.assembler import assemble_context, split_context_by_directory
from code_intel.synthesis.index import FeatureIndex
from code_intel.synthesis.prompts import format_context_for_llm
from code_intel.synthesis.store import FeatureStore, _chunk_markdown_sections, _parse_frontmatter, write_feature_doc
from code_intel.synthesis.synthesizer import DEFAULT_MODEL, TOKEN_BUDGET, synthesize_feature, synthesize_parallel
from pipeline.api_client_mapper import map_api_clients
from pipeline.call_tracer import trace_calls
from pipeline.community import detect_communities
from pipeline.coupling import detect_coupling
from pipeline.dead_code import detect_dead_code
from pipeline.entry_points import detect_entry_points
from pipeline.feature_flag_detector import detect_feature_flags
from pipeline.file_walker import walk_repo
from pipeline.fingerprint import (
    BuildManifest,
    ChangedFileSet,
    _git_commit_count_between,
    _git_rev_parse,
    _git_sha_exists,
    _is_python_source,
    _is_ts_source,
    compute_changed_files,
    create_manifest,
    merge_worktree_changes,
    worktree_changed_paths,
)
from pipeline.heritage import analyze_heritage
from pipeline.import_resolver import resolve_imports
from pipeline.name_cascade import changed_definition_names, files_mentioning, graph_definition_names
from pipeline.parse_cache import with_parse_session
from pipeline.parser import parse_repo
from pipeline.process_detector import detect_processes
from pipeline.references import collect_name_reads
from pipeline.scan import ScanContext, build_scan_context
from pipeline.structure_sync import sync_file_structure
from pipeline.ts_file_walker import walk_ts_repo
from pipeline.ts_import_resolver import resolve_ts_imports
from pipeline.ts_parser import parse_ts_repo
from pipeline.type_analyzer import analyze_types
from pipeline.validation import compute_build_stats, validate_call_depth
from search.bm25 import build_bm25_index
from search.build import default_source_roots, write_search_indexes
from search.embeddings import build_embedding_index, embeddings_configured
from search.local_embed import DEFAULT_MODEL as DEFAULT_EMBED_MODEL
from search.local_embed import MODEL_ENV as EMBED_MODEL_ENV
from search.local_embed import MODELS as EMBED_MODELS
from search.local_embed import load_local_embedder
from search.text_repr import generate_text_representations

DEFAULT_DB_PATH = ".code-intel/graph.db"
DEFAULT_PORT = 8765

# Incremental build thresholds (Phase 46)
INCREMENTAL_FILE_PCT_THRESHOLD = 0.30  # D-13: >30% files -> full rebuild
INCREMENTAL_COMMIT_THRESHOLD = 100  # D-14: >100 commits -> full rebuild
INCREMENTAL_CASCADE_CAP = 500  # D-05: >500 cascade files -> full rebuild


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


def _refresh_root_walk(repo_path: Path, scan: ScanContext, no_language: tuple[str, ...]) -> KnowledgeGraph:
    """Keep files from unchanged plug-ins when rebuilding the root skeleton after a Python edit."""
    from pipeline.build import legacy_plans
    from pipeline.languages import load_plugins

    plugins = load_plugins()
    disabled = _disabled_languages(plugins, no_language, scan)
    plan = legacy_plans(repo_path, None, plugins, disabled=disabled, scan=scan)[0]
    return walk_repo(repo_path, extensions=plan.walk_extensions, **scan.walk_kwargs("be", repo_path))


def _changed_by_full_build_languages(
    repo_path: Path, old_sha: str, new_sha: str, scan: ScanContext, dirty: AbstractSet[str] = frozenset()
) -> list[str]:
    """Changed root-repo files (committed or ``dirty``) owned by a language plug-in other than python/typescript."""
    from pipeline.languages import load_plugins

    plugins = [p for p in load_plugins() if p.id not in ("python", "typescript")]
    if not plugins:
        return []
    owned = scan.source_predicate("be", lambda rel: any(p.owns(rel) for p in plugins))
    changes = compute_changed_files(repo_path, old_sha, new_sha, owned)
    paths = {*changes.added, *changes.modified, *changes.removed, *(p for pair in changes.renamed for p in pair)}
    return sorted(p for p in paths | set(dirty) if owned(p))


def _build_embeddings(text_reprs: dict[str, str], output_dir: Path, log: Callable[[str], None]) -> bool:
    """Build and save the Gemini embedding index when credentials are set; True if it was saved.

    Embeddings are optional, so without credentials the build is quiet: one verbose line when the extra is
    installed, and a full build's note names the local route instead (``_semantic_search_step``). With credentials,
    a failure (a malformed key, the extra not installed) warns on stderr and names the way out: BM25 and exact-name
    search do not need the index.
    """
    if not embeddings_configured():
        if has_extra("embeddings"):
            log("Embedding index skipped (no embedding credentials configured)")
        return False
    log("Building embedding index...")
    try:
        build_embedding_index(text_reprs, cache_dir=output_dir).save(output_dir / "embedding_index")
    except Exception as exc:  # any failure of the optional cloud step leaves a working graph; say why and move on
        click.echo(f"  Warning: Embedding index skipped ({exc})", err=True)
        click.echo("  Next: fix what the warning names, or unset GCP_CREDENTIALS_JSON: BM25 and exact-name search "
                   "work without it", err=True)
        return False
    log("Embedding index saved")
    return True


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
    if not _build_embeddings(text_reprs, output_dir, log) and local_embedder is None and (note := _semantic_search_off_note()):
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


def _in_backend_tree(path: str) -> bool:
    """True for paths of the main repo; the sibling frontend tree lives under ``frontend/``."""
    return path != "frontend" and not path.startswith("frontend/")


def _compute_cascade_set(
    graph: KnowledgeGraph,
    removed_node_ids: set[str],
) -> set[str]:
    """Find files whose imports targeted removed symbols (one level, per D-03).

    Args:
        graph: The current graph (after node removal but before edge removal).
        removed_node_ids: IDs of nodes that were removed from the graph.

    Returns:
        Set of file_path strings for files that need re-resolution.
    """
    # Only care about removed symbols (non-File nodes)
    removed_symbol_ids = {nid for nid in removed_node_ids if not nid.endswith(":File")}
    if not removed_symbol_ids:
        return set()

    cascade_files: set[str] = set()
    for edge in graph.iter_edges():
        if edge.type in (EdgeType.IMPORTS, EdgeType.CALLS):
            if edge.target_id in removed_symbol_ids:
                # Find the file_path of the source node
                source_node = graph.get_node(edge.source_id)
                if source_node:
                    cascade_files.add(source_node.file_path)
    return cascade_files


def _build_inputs_digest(scan: ScanContext, frontend_root: Path | None, no_language: tuple[str, ...] = ()) -> str:
    """Digest of what a build reads besides the repo's commit: tool version, config file, patterns, options."""
    # a change in graph shape (pipeline.GRAPH_FORMAT) is a change of input, like a new tool version
    import code_intel
    from pipeline import GRAPH_FORMAT

    source = getattr(scan.config, "source", None) if scan.config is not None else None
    try:
        config_bytes = Path(source).read_bytes() if source else b""
    except OSError:
        config_bytes = b"unreadable"
    h = hashlib.sha256()
    for part in (code_intel.__version__, f"graph-format-{GRAPH_FORMAT}", scan.fingerprint() or "", str(source or ""),
                 str(frontend_root.resolve()) if frontend_root else "", ",".join(sorted(no_language))):
        h.update(part.encode() + b"\0")
    h.update(config_bytes)
    return h.hexdigest()[:32]


def _worktree_clean(root: Path) -> bool:
    """No tracked file differs from HEAD (staged or not). Untracked files are not scanned, so they don't count."""
    try:
        out = subprocess.run(
            ["git", "status", "--porcelain", "--untracked-files=no"], cwd=root, capture_output=True, text=True,
            timeout=60, check=True,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return not out.strip()


def _nothing_to_build(
    repo_path: Path, db_path: Path, output_dir: Path, frontend_root: Path | None, manifest: BuildManifest,
    inputs_digest: str | None,
) -> bool:
    """True when the stored graph already is what a build would produce: same commit(s), same inputs, clean tree.

    ``inputs_digest`` is None when the worktree is dirty now, and the manifest's is None when it was dirty at the
    last build, so both builds must have read clean trees.
    """
    if not inputs_digest or manifest.inputs_digest != inputs_digest:
        return False
    if not (db_path.exists() and (output_dir / "graph.pickle").exists()):
        return False
    if _git_rev_parse(repo_path) != manifest.be_commit_sha:
        return False
    if frontend_root and frontend_root.exists():
        if not manifest.fe_commit_sha or _git_rev_parse(frontend_root) != manifest.fe_commit_sha:
            return False
    elif manifest.fe_commit_sha:
        return False
    return True


def _published_is_current(
    repo_path: Path, published: Path | None, frontend: str, exclude: tuple[str, ...], exclude_file: Path | None,
    config: Path | None, no_language: tuple[str, ...], verbose: bool,
) -> bool:
    """The no-op fast path, checked against the published revision before anything is locked, staged or copied.

    The same check also runs inside _try_incremental_build, against staging. With revisions it would pass there too:
    staging holds the published manifest and, for an incremental build, a copy of its database. The wrapper would
    then publish an identical revision: a database copy, a new CURRENT, and a state directory that is no longer
    byte-identical. Checking here first keeps a no-op read-only (0.1 s of pipeline on Django; the rest is startup).
    """
    from code_intel.repo_config import ConfigError

    stage("read_cache")
    if published is None:  # nothing built yet
        return False
    manifest = BuildManifest.load(published)
    if manifest is None:
        return False
    try:
        scan = build_scan_context(repo_path, exclude, exclude_file, config)
    except ConfigError:
        return False  # the build reports it
    if manifest.path_filter != scan.fingerprint():
        return False
    frontend_root = Path(frontend) if frontend else None
    roots = [repo_path] + ([frontend_root] if frontend_root and frontend_root.exists() else [])
    if not all(_worktree_clean(root) for root in roots):
        return False
    digest = _build_inputs_digest(scan, frontend_root, no_language)
    if not _nothing_to_build(repo_path, published / "graph.db", published, frontend_root, manifest, digest):
        return False
    no_op()  # --profile reports mode "noop"
    if verbose:
        click.echo("  [  0.0s] Nothing changed since the last build (same commit, inputs and clean worktree) -- graph kept")
        click.echo("  [  0.0s] Incremental build complete")
    return True


def _try_incremental_build(
    repo_path: Path,
    db_path: Path,
    output_dir: Path,
    frontend_root: Path | None,
    verbose: bool,
    _log: Callable[[str], None],
    scan: ScanContext | None = None,
    inputs_digest: str | None = None,
    no_language: tuple[str, ...] = (),
) -> bool:
    """Attempt an incremental build. Returns True on success, False for fallback to full build.

    Implements the incremental pipeline per CONTEXT.md decisions D-01 through D-19.
    Any error is caught by the caller (build()) and triggers a full build fallback.
    """
    from code_intel.db import KuzuAdapter

    # Step 1: Load manifest (D-17)
    stage("read_cache")
    manifest = BuildManifest.load(output_dir)
    if manifest is None:
        _log("No manifest found -- falling back to full build")
        return False
    scan = scan or ScanContext()
    if manifest.path_filter != scan.fingerprint():
        _log("Include/exclude patterns changed -- falling back to full build")
        return False

    # Step 2: Validate SHAs exist in git
    if not _git_sha_exists(repo_path, manifest.be_commit_sha):
        _log(f"BE SHA {manifest.be_commit_sha} not found -- falling back to full build")
        return False
    if frontend_root and frontend_root.exists() and manifest.fe_commit_sha:
        if not _git_sha_exists(frontend_root, manifest.fe_commit_sha):
            _log(f"FE SHA {manifest.fe_commit_sha} not found -- falling back to full build")
            return False

    # Step 2b: no-op fast path -- same commit(s), same inputs, clean worktree: the stored graph is current.
    if _nothing_to_build(repo_path, db_path, output_dir, frontend_root, manifest, inputs_digest):
        _log("Nothing changed since the last build (same commit, inputs and clean worktree) -- graph kept")
        no_op()  # --profile reports mode "noop": no stage after read_cache ran
        _log("Incremental build complete")
        return True

    # Step 3: Load pickle and verify checksum (D-16)
    pickle_path = output_dir / "graph.pickle"
    if not pickle_path.exists():
        _log("Pickle file not found -- falling back to full build")
        return False

    if manifest.pickle_checksum:
        h = hashlib.sha256()
        with open(pickle_path, "rb") as f:
            while chunk := f.read(8192):
                h.update(chunk)
        actual_checksum = h.hexdigest()
        if actual_checksum != manifest.pickle_checksum:
            _log("Pickle checksum mismatch -- falling back to full build")
            return False

    graph, symbol_table = KnowledgeGraph.deserialize(pickle_path)
    # The stored rows of the base, taken before anything changes: the database in staging is a copy of exactly
    # this graph (the pickle and the DB are written from the same normalised graph), so the diff against the final
    # graph is what the database needs. About 0.3 s on Django (52k nodes, 135k edges), against ~19 s for a rewrite.
    base_rows = storage_fingerprint(graph) if db_path.exists() else None

    # Step 4: Compute changed file sets
    stage("git_diff")
    be_head = _git_rev_parse(repo_path)
    be_changes = compute_changed_files(repo_path, manifest.be_commit_sha, be_head, scan.source_predicate("be", _is_python_source))
    # Uncommitted edits: a full build reads the working tree, so re-read every file that is dirty now or was dirty
    # when the stored graph was built (the graph holds those edits).
    be_dirty = set(worktree_changed_paths(repo_path)) | {p for p in manifest.dirty_files if not p.startswith("frontend/")}
    graph_files = {n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path}
    if be_dirty:
        n_dirty = merge_worktree_changes(be_changes, be_dirty, scan.source_predicate("be", _is_python_source), repo_path,
                                         graph_files)
        _log(f"{n_dirty} uncommitted (or previously uncommitted) source file(s) to re-read")
    other = _changed_by_full_build_languages(repo_path, manifest.be_commit_sha, be_head, scan, be_dirty)
    if other:
        _log(f"{len(other)} changed file(s) of a language without incremental support (e.g. {other[0]}) -- falling back to full build")
        return False

    fe_changes = ChangedFileSet()
    fe_head = ""
    if frontend_root and frontend_root.exists() and manifest.fe_commit_sha:
        fe_head = _git_rev_parse(frontend_root)
        fe_changes = compute_changed_files(frontend_root, manifest.fe_commit_sha, fe_head, scan.source_predicate("fe", _is_ts_source))
        fe_dirty = set(worktree_changed_paths(frontend_root)) | {
            p.removeprefix("frontend/") for p in manifest.dirty_files if p.startswith("frontend/")}
        if fe_dirty:
            fe_files = {p.removeprefix("frontend/") for p in graph_files if p.startswith("frontend/")}
            merge_worktree_changes(fe_changes, fe_dirty, scan.source_predicate("fe", _is_ts_source), frontend_root,
                                   fe_files)

    # Step 5: Check commit count (D-14)
    be_commit_count = _git_commit_count_between(repo_path, manifest.be_commit_sha, be_head)
    if be_commit_count > INCREMENTAL_COMMIT_THRESHOLD:
        _log(f"BE {be_commit_count} commits behind (>{INCREMENTAL_COMMIT_THRESHOLD}) -- falling back to full build")
        return False
    if frontend_root and frontend_root.exists() and manifest.fe_commit_sha and fe_head:
        fe_commit_count = _git_commit_count_between(frontend_root, manifest.fe_commit_sha, fe_head)
        if fe_commit_count > INCREMENTAL_COMMIT_THRESHOLD:
            _log(f"FE {fe_commit_count} commits behind (>{INCREMENTAL_COMMIT_THRESHOLD}) -- falling back to full build")
            return False

    # Step 6: Check file percentage (D-13)
    file_node_count = sum(1 for n in graph.iter_nodes() if n.kind == NodeKind.FILE)
    total_changed = be_changes.total_count + fe_changes.total_count
    if file_node_count > 0 and total_changed / file_node_count > INCREMENTAL_FILE_PCT_THRESHOLD:
        _log(
            f"{total_changed}/{file_node_count} files changed "
            f"({total_changed / file_node_count:.0%} > {INCREMENTAL_FILE_PCT_THRESHOLD:.0%}) "
            "-- falling back to full build"
        )
        return False

    # Step 7: Collect all changed file paths
    # A rename is remove(old) + add(new): the old path's nodes must go too.
    be_gone_paths: set[str] = set(be_changes.removed) | {old for old, _ in be_changes.renamed}
    be_changed_paths: set[str] = set(be_changes.added + be_changes.modified) | be_gone_paths
    be_changed_paths.update(new for _, new in be_changes.renamed)

    fe_changed_paths: set[str] = set()
    for f in fe_changes.added + fe_changes.modified + fe_changes.removed:
        fe_changed_paths.add(f"frontend/{f}" if not f.startswith("frontend/") else f)
    for old, new in fe_changes.renamed:
        fe_changed_paths.add(f"frontend/{old}" if not old.startswith("frontend/") else old)
        fe_changed_paths.add(f"frontend/{new}" if not new.startswith("frontend/") else new)

    all_changed_paths = be_changed_paths | fe_changed_paths

    # Step 8: Cross-repo stage skipping (INCR-10)
    run_py_stages = not be_changes.is_empty
    run_ts_stages = not fe_changes.is_empty

    _log(
        f"Incremental: {total_changed} files changed "
        f"(BE={be_changes.total_count}, FE={fe_changes.total_count})"
    )

    # Definition names the previous build saw in changed files (for the name-keyed cascade).
    stage("cascade")
    old_def_names = graph_definition_names(graph, be_changed_paths)
    tracked_py = {n.file_path for n in graph.iter_nodes() if n.kind == NodeKind.FILE and n.file_path.endswith(".py")}

    # Step 10: Remove old nodes for changed+removed files
    removed_ids = graph.remove_nodes_for_files(all_changed_paths)
    removed_id_set = set(removed_ids)
    _log(f"Removed {len(removed_ids)} nodes for changed files")

    # Step 11: Compute cascade set (D-03, D-05)
    cascade_files = _compute_cascade_set(graph, removed_id_set)
    # Name-keyed cascade: unchanged files that mention a name whose definitions changed
    # (an import that now resolves, a fuzzy call that is now ambiguous). Edge-keyed
    # cascade cannot see them because they had no edge into the changed files.
    added_or_gone = set(be_changes.added) | {p for pair in be_changes.renamed for p in pair} | be_gone_paths
    changed_names = changed_definition_names(
        old_def_names, repo_path, be_changed_paths - be_gone_paths, added_or_gone
    )
    if changed_names:
        named = files_mentioning(repo_path, changed_names, tracked_py - be_changed_paths - cascade_files)
        if named:
            _log(f"Name cascade: {len(named)} files mention {len(changed_names)} changed names")
            cascade_files |= named
    if len(cascade_files) + len(all_changed_paths) > INCREMENTAL_CASCADE_CAP:
        _log(
            f"Cascade set too large ({len(cascade_files)} + {len(all_changed_paths)} "
            f"> {INCREMENTAL_CASCADE_CAP}) -- falling back to full build"
        )
        return False
    if cascade_files:
        _log(f"Cascade: {len(cascade_files)} additional files need re-resolution")

    # Step 12: Remove edges sourced from removed nodes and cascade file nodes
    cascade_node_ids: set[str] = set()
    for node in graph.iter_nodes():
        if node.file_path in cascade_files:
            cascade_node_ids.add(node.id)
    graph.remove_edges_for_sources(removed_id_set | cascade_node_ids)

    # Step 13: Remove SymbolTable entries for changed + cascade files
    symbol_table.remove_for_files(all_changed_paths | cascade_files)

    # Step 14: Re-parse changed Python files
    all_py_reprocess = (be_changed_paths | {f for f in cascade_files if f.endswith(".py")}) - be_gone_paths
    if run_py_stages or be_head != manifest.be_commit_sha or be_dirty:  # sizes of non-source files too
        _log("Refreshing tracked files and folders...")
        stage("walk")
        fresh_walk = _refresh_root_walk(repo_path, scan, no_language)
        for node in fresh_walk.iter_nodes():
            if node.file_path in be_changed_paths:
                graph.add_node(node)
        # Folder/File skeleton: rebuild from the walk (new folders, deleted files, non-source files).
        sync_stats = sync_file_structure(graph, fresh_walk, in_scope=_in_backend_tree)
        _log(f"File structure synced: {sync_stats}")
    if run_py_stages:
        stage("parse")
        graph, new_st = parse_repo(graph, repo_path, changed_files=all_py_reprocess)
        for _qname, node in new_st.items():
            symbol_table.add(node)

    # Step 15: Re-parse changed TS files
    all_ts_reprocess = (fe_changed_paths | {f for f in cascade_files if f.startswith("frontend/")}) - {
        f"frontend/{f}" if not f.startswith("frontend/") else f
        for f in fe_changes.removed + [old for old, _ in fe_changes.renamed]
    }
    if run_ts_stages and frontend_root:
        _log("Re-walking and re-parsing changed TypeScript files...")
        stage("walk")
        ts_walk = walk_ts_repo(frontend_root, subdirs=None, **scan.walk_kwargs("fe", frontend_root))
        for node in ts_walk.iter_nodes():
            if node.file_path in fe_changed_paths:
                graph.add_node(node)
        for edge in ts_walk.iter_edges():
            if any(
                node.file_path in fe_changed_paths
                for nid in (edge.source_id, edge.target_id)
                if (node := graph.get_node(nid)) is not None
            ):
                graph.add_edge(edge)
        stage("parse")
        graph, ts_st = parse_ts_repo(graph, frontend_root, changed_files=all_ts_reprocess)
        for _qname, node in ts_st.items():
            symbol_table.add(node)

    # Step 16: Re-resolve imports/calls scoped to changed + cascade files
    if run_py_stages:
        _log("Re-resolving Python imports and calls...")
        stage("resolve_imports")
        graph = resolve_imports(graph, symbol_table, repo_path, changed_files=all_py_reprocess)
        stage("trace_calls")
        graph = trace_calls(graph, symbol_table, repo_path, changed_files=all_py_reprocess)
        graph = collect_name_reads(graph, repo_path, changed_files=all_py_reprocess)
    if run_ts_stages and frontend_root:
        _log("Re-resolving TypeScript imports and calls...")
        stage("resolve_imports")
        graph = resolve_ts_imports(graph, symbol_table, frontend_root, changed_files=all_ts_reprocess)
        from pipeline.languages.ts_calls import trace_ts_calls

        stage("ts_trace_calls")  # its own mark, so --profile shows the tracer's cost apart from Python's
        trace_ts_calls(graph, frontend_root, changed_files=all_ts_reprocess)

    # Step 17: Scoped analysis stages — only run when files changed (Bug 1 fix)
    if total_changed > 0:
        if run_ts_stages and frontend_root:
            _log("Re-detecting feature flags and API clients...")
            stage("flags")
            graph = detect_feature_flags(graph, frontend_root, repo_path)
            stage("api_clients")
            graph = map_api_clients(graph, frontend_root)
        _log("Re-detecting entry points...")
        stage("entry_points")
        graph = detect_entry_points(graph, repo_path, changed_files=all_changed_paths, frontend_root=frontend_root)

        _log("Running scoped analysis stages...")
        # Cascade files lost all their outgoing edges above (remove_edges_for_sources), so
        # heritage and type edges must be rebuilt for them too, not only for changed files.
        reanalyze = all_changed_paths | cascade_files
        stage("heritage")
        graph = analyze_heritage(graph, symbol_table, repo_path, changed_files=reanalyze)
        stage("types")
        graph = analyze_types(graph, symbol_table, repo_path, changed_files=reanalyze)

    # Co-change coupling reads a sliding window of git history: any new commit, even one that
    # touches no source file, can change any pair (and cascade files lost their coupling edges
    # above). Recompute it over the whole window, exactly as a full build does (one `git log`),
    # whenever HEAD moved; with HEAD unchanged the window and the result are the same.
    if total_changed > 0 or be_head != manifest.be_commit_sha:
        stage("coupling")
        graph.remove_edges_of_type(EdgeType.COUPLED_WITH)
        graph = detect_coupling(graph, repo_path)

    # Step 18-19: Layer 2 (communities, processes, dead code) is recomputed from the final
    # Layer-1 graph exactly as a full build computes it, whenever anything changed. The old
    # smart-skip (edge delta <= 100) kept communities whose members had moved, lost
    # memberships of re-parsed symbols, and left dead-code marks stale until a full build.
    # It costs about 3 s on a 50k-node graph.
    if total_changed > 0:
        _log("Recomputing graph-global stages (communities, processes, dead code)...")
        stage("layer2_prep")
        graph.clear_layer2()
        graph.normalize_for_storage()  # Layer 2 sees the stored graph (no duplicate/dangling edges)
        graph.canonicalize_order()
        stage("communities")
        graph = detect_communities(graph, repo_path)
        stage("processes")
        graph = detect_processes(graph, repo_path)
        stage("dead_code")
        graph = detect_dead_code(graph, repo_path)
    # Removing changed symbols' MEMBER_OF / STEP_IN_PROCESS edges can leave empty
    # Community / Process nodes whichever branch ran above.
    stage("storage_prep")
    orphan_c, orphan_p = graph.remove_orphan_layer2_nodes()
    if orphan_c or orphan_p:
        _log(f"Removed {orphan_c} empty communities, {orphan_p} empty processes")

    # Step 20: Persist (the pickle and the DB hold the same, normalised graph)
    dangling, duplicates, externals = graph.normalize_for_storage()
    _log(f"Not stored: {dangling} dangling and {duplicates} duplicate edges, {externals} unreferenced externals")
    _log("Serializing pickle...")
    stage("serialize")
    new_checksum = KnowledgeGraph.serialize(graph, symbol_table, pickle_path)

    # The database: patch the private copy of the base with the exact row delta (StorageDelta). apply_delta falls
    # back to drop + bulk_load itself when the delta is broad (COPY into empty tables is ~10x faster per batch than
    # many deletes), and a None delta (no seeded copy) always rewrites.
    stage("delta")
    delta = None
    if base_rows is not None:
        delta, _ = compute_storage_delta(base_rows, graph, files_changed=all_changed_paths)
        _log(f"Storage delta: {delta.summary()}")
    stage("database")
    _log("Writing KuzuDB...")
    adapter = KuzuAdapter(db_path)
    adapter.init_db()
    adapter.apply_delta(graph, delta)
    _log(f"Database: {'patched' if getattr(adapter, '_patched', False) else 'rewritten'}")  # which path apply_delta took

    # Step 21: Search indexes (D-06/D-07/D-08)
    # Text representations are regenerated from the final graph, as a full build does.
    # Merging only changed files' entries into the old file kept ghosts: re-detected
    # communities and processes stayed searchable under old IDs, new folders were missing,
    # and cascade files kept stale text. Generation already covered the whole graph.
    _log("Updating search indexes...")
    stage("search_text")
    existing_text_reprs = generate_text_representations(graph)

    # Write the text sidecar and rebuild BM25 + symbol index fully (D-07)
    _log("Rebuilding BM25 index...")
    stage("search_index")
    write_search_indexes(graph, output_dir, existing_text_reprs, build_bm25=build_bm25_index,
        source_roots=default_source_roots(repo_path, frontend_root), embedder="auto", delta=delta,
    )

    # Rebuild embedding index fully (D-08)
    stage("embeddings")
    _build_embeddings(existing_text_reprs, output_dir, _log)

    # Step 23: Write manifest with updated pickle_checksum
    _log("Writing build manifest...")
    stage("manifest")
    manifest_out = create_manifest(
        be_repo=repo_path,
        fe_repo=frontend_root,
        graph_node_count=graph.node_count,
        graph_edge_count=graph.edge_count,
        symbol_table=symbol_table,
    )
    manifest_out.pickle_checksum = new_checksum
    manifest_out.path_filter = scan.fingerprint()
    manifest_out.inputs_digest = inputs_digest
    manifest_out.excluded = manifest.excluded
    manifest_out.save(output_dir)

    _log("Incremental build complete")
    return True


def _disabled_languages(plugins, no_language: tuple[str, ...], scan: ScanContext) -> set[str]:
    """Languages switched off by --no-language, [languages] disabled, or left out of [languages] enabled."""
    cfg = scan.config
    disabled = set(no_language) | set(getattr(cfg, "languages_disabled", ()) or ())
    enabled = set(getattr(cfg, "languages_enabled", ()) or ())
    if enabled:
        disabled |= {p.id for p in plugins if p.id not in enabled}
    known = {p.id for p in plugins}
    unknown = sorted((set(no_language) | enabled) - known)
    if unknown:
        _fail(f"unknown language(s) {', '.join(unknown)}; known: {', '.join(sorted(known))}",
              "`code-intel languages` lists the plug-ins and whether each grammar is installed")
    return disabled


@click.group()
def cli() -> None:
    """Code Intelligence CLI."""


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
    help="Path to a sibling frontend (TypeScript/TSX) repository. Leave empty to skip TS parsing.",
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
    repo_path = Path(repo).resolve()
    # Fail before any state is created when --repo can be nothing we build. A folder with a config may list [[repos]]
    # and need not be a repository itself; _build_into decides once the config is read.
    if not (config or find_config(repo_path)):
        _require_git_repo(repo_path)
    store = RevisionStore(Path(db).parent)
    started = time.perf_counter()
    # With --json, stdout carries only the summary: every progress line the build prints goes to stderr.
    with contextlib.redirect_stdout(sys.stderr) if as_json else contextlib.nullcontext():
        mode, revision = _publish_build(repo_path, store, started, repo, db, verbose, enrich, full_enrichment, incremental,
                                        frontend, exclude, exclude_file, config, no_language)
    if as_json:
        click.echo(_build_json(mode, revision, time.perf_counter() - started, db, store.state_dir))


def _require_git_repo(repo_path: Path) -> None:
    """Stop with the next step when *repo_path* is not a git checkout: the walker indexes the files git tracks."""
    if not (repo_path / ".git").exists():
        _fail(f"{repo_path} is not a git repository (code-intel indexes the files git tracks).",
              "pass --repo <path to a git checkout>, or run `git init && git add -A` there first")


def _publish_build(
    repo_path: Path, store: RevisionStore, started: float, repo: str, db: str, verbose: bool, enrich: bool,
    full_enrichment: bool, incremental: bool, frontend: str, exclude: tuple[str, ...], exclude_file: Path | None,
    config: Path | None, no_language: tuple[str, ...],
) -> tuple[str, Revision | None]:
    """Build into a staging revision and publish it, or find the published one current. Returns the build's mode
    (full, incremental or current) and the revision now published."""
    if incremental and _published_is_current(repo_path, store.input_dir(), frontend, exclude, exclude_file, config,
                                             no_language, verbose):
        current = store.current()
        click.echo(f"Graph is current (revision {current.rev if current else 'legacy'}); nothing to build")
        return "current", current
    bootstrap = store.input_dir() is None  # nothing was queryable before this build
    try:
        with store.lock():
            # An incremental build patches a private copy of the current database (StorageDelta + apply_delta).
            staging = store.stage(seed_from=store.input_dir(), seed_db=incremental)
            try:
                went_incremental = _build_into(
                    repo, str(staging / Path(db).name), verbose, enrich, full_enrichment, incremental, frontend,
                    exclude, exclude_file, config, no_language,
                )
                manifest = BuildManifest.load(staging)
                revision = store.publish(staging, manifest.be_commit_sha if manifest else "")
            except BaseException:
                store.discard(staging)
                raise
            record_update(store.state_dir, repo_path, revision.rev, revision.sha, time.perf_counter() - started,
                          incremental=bool(went_incremental), update=not bootstrap)  # SLO: commit -> queryable
            store.gc()
    except BuildLocked as exc:
        _fail(f"{exc}.", "try again when it finishes", code=3)
    click.echo(f"Published revision {revision.rev}")
    return ("incremental" if went_incremental else "full"), revision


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
) -> bool:
    """Run the build pipeline into the directory of ``db`` (a staging revision). True if it ran incrementally."""
    repo_path = Path(repo).resolve()
    from code_intel.repo_config import ConfigError

    try:
        scan = build_scan_context(repo_path, exclude, exclude_file, config)
    except ConfigError as exc:
        _fail(str(exc))
    if len(scan.config.repos) > 1:  # [[repos]]: --repo names the folder that holds the config, not a repository
        from code_intel.workspace_build import build_workspace
        from pipeline.languages import load_plugins

        plugins = load_plugins()
        disabled = _disabled_languages(plugins, no_language, scan)
        build_workspace(scan, repo_path, Path(db), plugins=plugins, disabled=disabled, frontend=frontend,
                        incremental=incremental, enrich=enrich, verbose=verbose)
        return False  # several repositories always build in full
    _require_git_repo(repo_path)

    db_path = Path(db)
    output_dir = db_path.parent
    output_dir.mkdir(parents=True, exist_ok=True)

    # ── Incremental build (Phase 46) ──
    frontend_root_inc = Path(frontend) if frontend else None
    inputs_digest: str | None = _build_inputs_digest(scan, frontend_root_inc, no_language)
    roots = [repo_path] + ([frontend_root_inc] if frontend_root_inc and frontend_root_inc.exists() else [])
    if not all(_worktree_clean(root) for root in roots):
        inputs_digest = None  # a graph read from uncommitted edits is never the base of a no-op

    incremental_succeeded = False
    if incremental:
        start_inc = time.time()

        if verbose:
            logging.basicConfig(level=logging.INFO, format="  [%(name)s] %(message)s")

        def _log_inc(msg: str) -> None:
            if verbose:
                elapsed = time.time() - start_inc
                click.echo(f"  [{elapsed:5.1f}s] {msg}")

        try:
            incremental_succeeded = _try_incremental_build(
                repo_path,
                db_path,
                output_dir,
                frontend_root_inc,
                verbose,
                _log_inc,
                scan,
                inputs_digest,
                no_language=no_language,
            )
        except Exception as exc:
            click.echo(f"  Incremental build failed ({exc}), falling back to full build")

    if incremental_succeeded:
        return True

    if incremental:
        full_fallback()
    stage("initialize_db")
    start = time.time()

    if verbose:
        logging.basicConfig(level=logging.INFO, format="  [%(name)s] %(message)s")

    def _log(msg: str) -> None:
        if verbose:
            elapsed = time.time() - start
            click.echo(f"  [{elapsed:5.1f}s] {msg}")

    # Initialize KuzuDB (clean build)
    from code_intel.db import KuzuAdapter

    adapter = KuzuAdapter(db_path)
    adapter.init_db()
    adapter.drop_and_recreate()

    # ── Languages: skeleton, then parse → imports → calls for every (repository, plug-in) ──
    from pipeline.build import build_languages, legacy_plans
    from pipeline.languages import load_plugins

    frontend_root = Path(frontend) if frontend else None
    plugins = load_plugins()
    disabled = _disabled_languages(plugins, no_language, scan)
    try:
        plans = legacy_plans(repo_path, frontend_root, plugins, disabled=disabled, scan=scan, log=_log)
    except ValueError as exc:
        _fail(str(exc))
    if len(plans) == 1:
        _log("Frontend repository not found, skipping TypeScript parsing")
    lang_build = build_languages(plans)
    graph, symbol_table = lang_build.graph, lang_build.symtab
    for side, counts in scan.excluded().items():
        click.echo(f"  Excluded {sum(counts.values())} {side} file(s) by pattern: " + ", ".join(f"{p} ({n})" for p, n in counts.items()))

    # -- Feature flag detection (v1.2 Phase 39) --
    if frontend_root and frontend_root.exists():
        _log("Detecting feature flags...")
        stage("flags")
        graph = detect_feature_flags(graph, frontend_root, repo_path)
        _log(f"Feature flags detected, {graph.node_count} nodes, {graph.edge_count} edges")

    # ── Entry points (Phase 17+18) ──
    _log("Detecting entry points...")
    stage("entry_points")
    graph = detect_entry_points(graph, repo_path, frontend_root=frontend_root)

    # -- API client mapping (v1.2 Phase 40) --
    if frontend_root and frontend_root.exists():
        _log("Mapping API clients...")
        stage("api_clients")
        graph = map_api_clients(graph, frontend_root)
        _log(f"API clients mapped, {graph.node_count} nodes, {graph.edge_count} edges")

    # ── Analysis stages (Phases 6-10) ──
    _log("Analyzing heritage...")
    stage("heritage")
    graph = analyze_heritage(graph, symbol_table, repo_path)

    _log("Analyzing types...")
    stage("types")
    graph = analyze_types(graph, symbol_table, repo_path)

    _log("Detecting communities...")
    stage("layer2_prep")
    graph.normalize_for_storage()  # Layer 2 sees the stored graph (no duplicate/dangling edges)
    graph.canonicalize_order()  # same Leiden input as an incremental build of the same content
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
    graph = detect_coupling(graph, repo_path)

    # The summary, the pickle and the DB all describe the stored graph: drop what the
    # DB would not store (dangling and duplicate edges) before counting.
    stage("storage_prep")
    dangling, duplicates, externals = graph.normalize_for_storage()
    _log(f"Not stored: {dangling} dangling and {duplicates} duplicate edges, {externals} unreferenced externals")

    # ── Graph quality validation ──
    _log("Validating graph quality...")
    stage("validation")
    depth_stats = validate_call_depth(graph)
    build_stats = compute_build_stats(graph)

    # ── Persist graph to KuzuDB ──
    _log("Saving to KuzuDB...")
    stage("database")
    adapter.bulk_load(graph)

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
        + edges_breakdown
        + f"  Call depth from entry points:\n"
        f"    Max: {depth_stats['max_depth']}\n"
        f"    Avg: {depth_stats['avg_depth']:.1f}\n"
        f"    Entry points: {depth_stats['entry_point_count']}\n"
        f"    Deep paths (2+ hops): {'yes' if depth_stats['has_deep_paths'] else 'no'}"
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
    manifest_out.inputs_digest = inputs_digest
    manifest_out.excluded = scan.excluded()
    manifest_out.save(output_dir)
    _log(f"Manifest saved: {output_dir / 'manifest.json'}")
    return False


_LOOPBACK_BINDS = frozenset({"127.0.0.1", "localhost", "::1"})


@cli.command()
@click.option("--port", default=DEFAULT_PORT, show_default=True, help="Port to listen on")
@click.option("--host", default="127.0.0.1", show_default=True, help="Address to bind; widen (e.g. 0.0.0.0) explicitly")
@click.option("--db", envvar="CODE_INTEL_DB", default=DEFAULT_DB_PATH, show_default=True, help="Path to KuzuDB database (env CODE_INTEL_DB)")
@click.option("--repo", envvar="CODE_INTEL_REPO", default=None, help="Repository the graph was built from (env CODE_INTEL_REPO; default: recorded at build time)")
@click.option("--token", envvar="CODE_INTEL_TOKEN", default=None, help="Require 'Authorization: Bearer <token>' (env CODE_INTEL_TOKEN)")
@click.option("--allowed-host", "allowed_hosts", multiple=True, help="Extra Host header name to accept (repeatable)")
@click.option("--cors-origin", "cors_origins", multiple=True, help="Browser origin allowed by CORS (repeatable; default none)")
@click.option("--verbose", is_flag=True, default=False, help="Show full request/response logging")
def serve(
    port: int, host: str, db: str, repo: str | None, token: str | None, allowed_hosts: tuple[str, ...],
    cors_origins: tuple[str, ...], verbose: bool,
) -> None:
    """Start the MCP server over HTTP (JSON-RPC transport), on localhost unless --host says otherwise."""
    # Imported here: fastapi + mcp cost ~0.35-1 s at import, which every other command would pay.
    from code_intel.explorer.app import create_serve_app

    db_path = _validate_db(db)
    logging.basicConfig(level=logging.DEBUG if verbose else logging.WARNING)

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
    from code_intel.extras import has_extra

    if not has_extra("synthesis"):
        _fail("synthesize needs the optional 'synthesis' extra.", "pip install 'code-intel[synthesis]'")
    if not os.getenv("ANTHROPIC_API_KEY"):
        _fail("ANTHROPIC_API_KEY not set.",
              "export ANTHROPIC_API_KEY=..., or use `code-intel docs` for module docs that need no LLM")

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
    import subprocess

    from pipeline.invariants import check_invariants, layer2_report, search_ghosts, strict_violations

    if strict and not baseline:
        _fail("--strict needs --baseline.", "pass --baseline <graph.db of a full build of the same commit>", code=2)

    def _load(path: str) -> KnowledgeGraph:
        pickle_path = resolve_graph(path).parent / "graph.pickle"
        if not pickle_path.exists():
            _fail(f"{pickle_path} not found.", f"build the graph first: code-intel build --repo <repo> --db {path}", code=2)
        graph, _ = KnowledgeGraph.deserialize(pickle_path)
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
    from code_intel.synthesis.module_docs import DocsOptions, generate_docs, load_graph

    repo_path = Path(repo).resolve()
    db_path = resolve_graph(Path(db) if db else repo_path / DEFAULT_DB_PATH)
    if not (db_path.parent / "graph.pickle").exists():
        _fail(f"no graph at {db_path.parent / 'graph.pickle'}.", f"build it first: code-intel build --repo {repo} --db {db_path}")
    out_dir = (Path(out) if Path(out).is_absolute() else repo_path / out).resolve()
    opts = DocsOptions(
        include_tests=include_tests, git=not no_git, only=modules, frontend_root=Path(frontend).resolve() if frontend else None,
        dry_run=dry_run or check,
    )
    result = generate_docs(load_graph(db_path), repo_path, out_dir, opts)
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

@cli.command()
@click.option("--repo", default=".", show_default=True, type=click.Path(file_okay=False, path_type=Path),
              help="Repository to set up (the agents start the server here)")
@click.option("--db", default=DEFAULT_DB_PATH, show_default=True, help="Graph the server serves (from `code-intel build`)")
@click.option("--agents", default="claude,codex,cursor", show_default=True,
              help="Comma list from claude, codex, cursor")
@click.option("--python", "python_exe", default=None, help="Interpreter that runs the server (default: this one)")
@click.option("--dry-run", is_flag=True, default=False, help="Show what would change; write nothing")
@click.option("--remove", is_flag=True, default=False, help="Take the server entries and the rules blocks out again")
@click.option("--show-rules", is_flag=True, default=False, help="Also print the rules block")
def setup(repo: Path, db: str, agents: str, python_exe: str | None, dry_run: bool, remove: bool, show_rules: bool) -> None:
    """Connect this repository's graph to coding agents: register the MCP server and write the trigger rules.

    Claude Code: .mcp.json + a managed block in CLAUDE.md. Codex: .codex/config.toml (trusted projects) + AGENTS.md.
    Cursor: .cursor/mcp.json + .cursor/rules/code-intel.mdc. Idempotent; only the managed parts are ever rewritten.
    """
    from code_intel.agent.setup import run_setup

    try:
        changes, block = run_setup(repo, db, agents.split(","), python=python_exe, dry_run=dry_run, remove=remove)
    except ValueError as e:
        raise click.UsageError(str(e)) from e
    root = repo.resolve()
    for ch in changes:
        click.echo(("[dry-run] " if dry_run else "") + ch.line(root))
    db_path = Path(db) if Path(db).is_absolute() else root / db
    if not remove and not db_path.exists():
        click.echo(f"note: no graph at {db_path} yet; build it with: code-intel build --repo {root} --db {db}")
    if show_rules and block:
        click.echo("\n" + block, nl=False)
    if any(ch.action == "refused" for ch in changes):
        sys.exit(1)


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

if __name__ == "__main__":
    cli()
