"""Refresh a stored graph to the working tree, re-analysing only what changed: the incremental build.

``refresh()`` starts from the graph a build stored in the staging revision (a copy of the published one), finds the
files that changed since (commits and uncommitted edits), re-parses them and the files that depend on them, recomputes
the graph-global stages exactly as a full build does, and writes the result: database (only the rows that differ), search
indexes and manifest. The result equals a full build of the same tree on every stored column
(decision 0041). When the change is too broad for this to pay, or a stored input is missing, it returns a `Fallback`
naming why, and the caller runs a full build into the same staging directory.

Whether a stored graph already is what a build would produce is asked first, in :mod:`code_intel.freshness.current`.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Iterable, Mapping
from collections.abc import Set as AbstractSet
from contextlib import closing, suppress
from dataclasses import dataclass, field, replace
from functools import cached_property
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING, NamedTuple

from code_intel.constants import ASIDE_EDGES, EdgeType, NodeKind
from code_intel.db import GraphStore, UnreadableDatabase
from code_intel.freshness.current import compare, is_waited, of_no_language, settings_that_move, waited_for, without_what_is_left
from code_intel.freshness.delta import RowChanges, stale_records
from code_intel.freshness.unreadable import as_noted, as_read_here, keep_texts, read_as_stored, read_hidden
from code_intel.graph import KnowledgeGraph, is_derived
from code_intel.models import Edge, Node
from code_intel.profiling import no_op, stage
from code_intel.skills.words import Directory, move_words, renew
from pipeline import checker, py_shown, ts_shown
from pipeline.api_client_mapper import match_api_calls, unlink_requests
from pipeline.build import RepoPlan, language_phases, legacy_plans
from pipeline.call_tracer import is_fuzzy, trace_calls
from pipeline.community import detect_communities
from pipeline.coupling import BuildHistory, detect_coupling
from pipeline.dead_code import detect_dead_code
from pipeline.entry_points import ROUTE_NODE_KINDS, detect_entry_points
from pipeline.file_state import MIXED, FileState, is_source
from pipeline.file_walker import walk_repo
from pipeline.fingerprint import (
    BuildManifest,
    ChangedFileSet,
    _git_commit_count_between,
    _git_rev_parse,
    _git_sha_exists,
    _is_python_source,
    _is_ts_source,
    changed_beside,
    changed_sources,
    create_manifest,
    listed,
    source_states,
)
from pipeline.frameworks.context import PreviousNotes
from pipeline.frameworks.stage import finds_routes_in
from pipeline.heritage import analyze_heritage
from pipeline.import_resolver import STAR, loaders, resolve_imports, waits_for
from pipeline.languages import UPDATED_BY_FILE, LanguagePlugin, cgo, load_plugins
from pipeline.languages.of_file import is_python, language_of
from pipeline.languages.python_checker import ask_again, ask_ahead
from pipeline.languages.ts_calls import trace_ts_calls
from pipeline.name_cascade import (
    Definition,
    GraphBindings,
    changed_definition_names,
    files_mentioning,
    graph_definitions,
)
from pipeline.package_names import says_the_same, tests_say_the_same
from pipeline.parse_cache import release_build_trees
from pipeline.parser import extract_file_symbols, parse_repo, parse_tree
from pipeline.process_detector import detect_processes
from pipeline.py_field_links import names_declared
from pipeline.py_fields import add_fields
from pipeline.py_imports import records
from pipeline.references import collect_name_reads
from pipeline.repo_files import LookedFor, RepoReads, noted, noting_reads
from pipeline.scan import ScanContext
from pipeline.source import leaving, read_source, read_source_text
from pipeline.structure_sync import sync_file_structure
from pipeline.symbol_table import SymbolTable
from pipeline.ts_file_walker import is_ts, walk_ts_repo
from pipeline.ts_files import frontend_files
from pipeline.ts_import_resolver import (
    imports_that_move,
    passes_everything_on,
    resolve_ts_imports,
    taken_from,
    takes_every_export_of,
    unknown_packages,
)
from pipeline.ts_parser import parse_file, parse_ts_repo, read_symbols
from pipeline.ts_real_paths import put_ts_back, ts_alone, ts_file_paths
from pipeline.type_analyzer import analyze_types
from pipeline.workspace_graph import FRONTEND
from search.bm25 import build_bm25_index
from search.build import default_source_roots, write_search_indexes, write_source_roots
from search.text_repr import generate_text_representations

if TYPE_CHECKING:
    from pipeline.ts_real_paths import TsSource

Log = Callable[[str], None]

# Past these, re-analysing the change costs about as much as a full build, so the build runs one instead.
MAX_CHANGED_FILE_SHARE = 0.30  # of the graph's files
MAX_COMMITS = 100  # between the stored graph and HEAD


@dataclass(frozen=True)
class Fallback:
    """Why this refresh needs a full build instead; the build logs "<reason> -- falling back to full build". ``said``: by language, what a
    type checker has said of the whole project on the way, which the full build then does not ask again."""

    reason: str
    said: Mapping[str, checker.Answers] = field(default_factory=dict)


@dataclass
class SourceState:
    """The mutable compiler state shared by CLI builds and in-memory reviews."""

    graph: KnowledgeGraph
    symbols: SymbolTable
    replay_routes: bool = field(default=False, kw_only=True)  # where a route can have moved, all are found from nothing
    words: Directory = field(default_factory=Directory, kw_only=True)  # of the stored graph: which of its files hold a word
    route_files: set[str] = field(default_factory=set, init=False)


@dataclass
class _Work(SourceState):
    """Only a persisted build has an old manifest and stored rows to compare with."""

    manifest: BuildManifest
    store: GraphStore  # open, and holding the rows it read


@dataclass(frozen=True)
class DoneWhole:
    """The languages whose phases an update runs again as a build does, by id, and all their files, before and now; of these,
    the ``changed`` ones. ``told``: those of them that get nothing of the last build, for another file changed that their phases asked
    for (``Cargo.toml``), and nothing says that they ask it again (``asks_settings_again``)."""

    languages: frozenset[str] = frozenset()
    files: frozenset[str] = frozenset()
    changed: ChangedFileSet = field(default_factory=ChangedFileSet)
    told: frozenset[str] = frozenset()


@dataclass(frozen=True)
class _Changes:
    """What changed since the stored graph was built, in graph paths (frontend files under ``frontend/``).

    Made once discovery is final. Each path set is computed on first use and kept: the stages test membership once
    per walked node, so a set rebuilt per test would cost O(nodes x changes). Like the sets they replace, they are
    shared by the stages, which read them and never change them.
    """

    be: ChangedFileSet
    fe: ChangedFileSet
    be_head: str
    whole_graph: bool = False  # another file changed that only the stages over the whole graph read
    routes: bool = False  # another file changed that the search for routes read
    ts_settings: bool = False  # another file changed that says where TypeScript imports lead
    whole: DoneWhole = field(default_factory=DoneWhole)
    waits: frozenset[str] | None = None  # for a question that does not wait for all (``waited_for``)
    left: frozenset[str] = frozenset()  # the changed files that it leaves to the next build
    moves: frozenset[str] = frozenset()  # of these, the settings of Python that need one (``settings_that_move``)
    taken: frozenset[str] = frozenset()  # the files that came or changed and that it takes in, settings too

    @cached_property
    def be_gone(self) -> set[str]:
        """Backend paths whose nodes must go."""
        return set(self.be.removed)

    @cached_property
    def packages(self) -> set[str]:
        """The folders that became a Python package, or are one no more."""
        return {
            folder for path in {*self.be.added, *self.be.removed} for folder, _, name in [path.rpartition("/")] if name == "__init__.py"
        }

    @cached_property
    def be_paths(self) -> set[str]:
        return {*self.be.added, *self.be.modified, *self.be.removed}

    @cached_property
    def fe_paths(self) -> set[str]:
        return {*self.fe.added, *self.fe.modified, *self.fe.removed}

    @cached_property
    def paths(self) -> set[str]:
        """The files whose nodes are made again: the changed ones, and all of a language that is done whole."""
        return self.be_paths | self.fe_paths | self.whole.files

    @cached_property
    def edited(self) -> set[str]:
        """The files whose text is another one: for the search index, which holds the text of each symbol."""
        whole = self.whole.changed
        return self.be_paths | self.fe_paths | {*whole.added, *whole.modified, *whole.removed}

    @property
    def count(self) -> int:
        return len(self.paths)


def in_backend_tree(path: str) -> bool:
    """True for paths of the main repo; the sibling frontend tree lives under ``frontend/``."""
    return path != "frontend" and not path.startswith("frontend/")


# ── the refresh ──────────────────────────────────────────────────────────────────────────────────────────────────


@noting_reads
@leaving()
def refresh(
    repo_path: Path,
    db_path: Path,
    frontend_root: Path | None,
    log: Log,
    scan: ScanContext | None = None,
    digest: str | None = None,
    disabled: AbstractSet[str] = frozenset(),
    *,
    ts: TsSource | None = None,
    history: BuildHistory | None = None,
    for_a_question: bool = False,
    relocated: bool = False,
) -> Fallback | None:
    """Bring the graph stored next to ``db_path`` up to date with the working tree; None when it is.
    ``for_a_question``: as far as a question waits for it (:func:`~code_intel.freshness.current.waited_for`).

    ``digest`` is the build's inputs digest. ``disabled`` names the language
    plug-ins switched off (--no-language, [languages]); the caller validates the names. ``ts`` is where the build
    reads TS/JS (``pipeline.ts_real_paths``). Exceptions propagate: the caller treats any of them as a fallback too.
    """
    output_dir = db_path.parent
    stage("read_cache")
    scan = scan or ScanContext()
    noted().scanner, noted().root = scan.scanner, repo_path
    manifest = _usable_manifest(output_dir, repo_path, frontend_root, scan, disabled, history, relocated=relocated)
    if isinstance(manifest, Fallback):
        return manifest
    if relocated or manifest.inputs_digest != digest:
        for_a_question = False  # it waits for a graph of other settings, which is to have every edit
    left: dict[str, str] | None = {} if for_a_question else None
    head = history.head if history else None
    seen = compare(
        repo_path, db_path, frontend_root, manifest, digest, scan, head, own_typescript=lambda: ts is not None and ts.real_paths, left=left
    )
    if seen.current:
        log("Nothing changed since the last build (same commit, inputs and files) -- graph kept")
        no_op()  # --profile reports mode "noop": no stage after read_cache ran
        log("Incremental build complete")
        return None
    # The stored graph's TS/JS layout must be this build's. Asked only here: finding it lists the files
    ts_real_paths = ts is not None and ts.real_paths
    if manifest.ts_at_real_paths != ts_real_paths:
        return Fallback("The repository's own TS/JS was built or left out last time, and is not now")
    from code_intel.skills.sites import Mounts  # here: a review updates without a store, and needs no search

    now = seen.now
    if relocated and manifest.read_files and not manifest.unanswered and not manifest.looked_for.changed_folders(repo_path):
        # Compare every file before opening the full graph. Even identical files can have a different history here.
        now = source_states(scan, repo_path, frontend_root, ts_real_paths, manifest.looked_for, manifest.read_files)
        if changed_sources(manifest.read_files, now).is_empty and changed_beside(manifest.read_files, now).is_empty:
            noted().at_start = now
            roots = default_source_roots(repo_path, frontend_root)
            with GraphStore(db_path) as store:
                store.init_db()
                links = store.renew_coupling(lambda graph: detect_coupling(graph, repo_path, history=history))
                move_words(store, manifest.read_files, now)
                renew(store, Mounts.by_root(roots))
            write_source_roots(output_dir, roots)
            current = create_manifest(repo_path, frontend_root, manifest.node_count, links, be_head=head)
            current.checkers = manifest.checkers
            current.read_files = dict(now)
            current.looked_for = manifest.looked_for
            _finish_manifest(current, manifest, output_dir, repo_path, frontend_root, scan, digest, disabled, ts_real_paths, None)
            return None
    work = _load_stored_graph(db_path, manifest)
    if isinstance(work, Fallback):
        return work
    with closing(work.store):
        if relocated and now and manifest.read_files:
            move_words(work.store, manifest.read_files, now)
        work.words = Directory(db_path)
        changes = _find_changes(
            repo_path,
            frontend_root,
            work,
            scan,
            log,
            disabled,
            ts_real_paths,
            history,
            now,
            for_a_question=for_a_question,
            relocated=relocated,
        )
        if isinstance(changes, Fallback):
            return changes
        if work.graph.unanswered:
            if work.graph.unanswered != {"python"}:  # an update asks Python's checker alone
                return Fallback("The stored build is without the answer of a type checker")
            stage("checker")
            answers = ask_ahead(work.graph, repo_path, changes.be_paths, changes.be_gone)
            if answers is not None:
                return Fallback("The type checker answers now, and its links are missing", {"python": answers})
        # A shallow copy can have a different history window even at the same commit.
        coupled = [] if relocated else work.graph.get_edges(EdgeType.COUPLED_WITH)
        changes = _update_sources(work, changes, repo_path, frontend_root, scan, log, disabled, ts_real_paths)
        if isinstance(changes, Fallback):
            return changes
        _recompute_global(work, changes, repo_path, frontend_root, log, history, coupled, relocated=relocated)
        rows = _write_graph(work, log)
        renew(work.store, Mounts.by_root(default_source_roots(repo_path, frontend_root)))
    _write_search_and_manifest(
        work,
        stale_records(work.graph, rows, changes.edited),
        output_dir,
        repo_path,
        frontend_root,
        scan,
        digest,
        log,
        disabled,
        ts_real_paths,
        be_head=history.head if history else None,
        changes=changes,
        relocated=relocated,
    )
    log("Incremental build complete")
    return None


def refresh_sources(
    work: SourceState,
    python: ChangedFileSet,
    typescript: ChangedFileSet,
    ts_settings: bool,
    routes: bool,
    whole: DoneWhole,
    root: Path,
    ts: TsSource,
    log: Log,
    disabled: AbstractSet[str],
) -> Fallback | None:
    """Update a private review graph. The caller owns global analysis and publication.

    The exported tree is authoritative even for a non-Python edit, which can
    affect File nodes without invalidating a single definition.
    """
    changes = _Changes(python, typescript, be_head="", routes=routes, ts_settings=ts_settings, whole=whole)
    done = _update_sources(work, changes, root, None, ts.scan, log, disabled, ts.real_paths)
    return done if isinstance(done, Fallback) else None


def _update_sources(
    work: SourceState,
    changes: _Changes,
    repo_path: Path,
    frontend_root: Path | None,
    scan: ScanContext,
    log: Log,
    disabled: AbstractSet[str],
    ts_real_paths: bool,
) -> _Changes | Fallback:
    """Both callers must invalidate exactly the same dependents, including shared routes. Returns what was done again: the
    changes, and the TypeScript files whose imports lead elsewhere now."""
    ts_walk, typescript = None, _TypeScript()
    ts_root = repo_path if ts_real_paths else frontend_root
    if ts_root and (changes.ts_settings or not changes.fe.is_empty):
        stage("walk")
        ts_walk = walk_ts_repo(ts_root, **scan.walk_kwargs("fe", ts_root), counted=_counted(work) if ts_real_paths else None)
        moved, asked = _moved_imports(work.graph, changes, ts_walk, ts_root, ts_real_paths)
        typescript = _ts_importers(work.graph, changes, moved, ts_root if ts_real_paths else None)
        typescript = replace(typescript, importers=typescript.importers | asked - changes.fe_paths)
        changes = replace(changes, fe=replace(changes.fe, modified=sorted({*changes.fe.modified, *(moved - changes.fe_paths)})))
    before = _stored_part(work.graph, changes.whole) if changes.whole.files and changes.whole.told != changes.whole.languages else None
    previous = None
    if changes.fe.modified and changes.paths == set(changes.fe.modified) and not (changes.ts_settings or changes.routes):
        previous = PreviousNotes(work.graph, changes.fe.modified)
    cascade = _invalidate(work, changes, typescript, repo_path, log)
    _reparse(work, changes, before, cascade.reparse, repo_path, frontend_root, ts_walk, scan, log, disabled, ts_real_paths)
    resolved = _reresolve(work, changes, cascade, repo_path, frontend_root, scan, log)
    if ts_real_paths and (changes.ts_settings or not changes.fe.is_empty):  # the settings also say what a package gives its users
        _redo_own_typescript(work, changes, cascade.reparse, typescript.quiet, repo_path, log)
    _reanalyze_changed(work, changes, resolved, repo_path, frontend_root, log, previous)
    release_build_trees()
    return changes


def _usable_manifest(
    output_dir: Path,
    repo_path: Path,
    frontend_root: Path | None,
    scan: ScanContext,
    disabled: AbstractSet[str],
    history: BuildHistory | None,
    *,
    relocated: bool = False,
) -> BuildManifest | Fallback:
    """The stored build's manifest, if a refresh can start from it."""
    from pipeline import GRAPH_FORMAT  # read at call time, as inputs_digest does

    manifest = BuildManifest.load(output_dir)
    if manifest is None:
        return Fallback("No manifest found")
    if manifest.path_filter != scan.fingerprint():
        return Fallback("Include/exclude patterns changed")
    if manifest.graph_format is None:
        return Fallback("The stored graph has no recorded format")
    if manifest.graph_format != GRAPH_FORMAT:  # the files that did not change would keep the old shape
        return Fallback("The stored graph uses a different format")
    if manifest.languages_off != sorted(disabled):  # an update parses changed files only
        return Fallback("The stored build had other languages, or did not record them")
    if sorted([*manifest.checkers, *manifest.unanswered]) != checker.asked():  # an update asks about changed files only
        return Fallback("The stored build has the answers of other type checkers")
    if not relocated:
        distance = history.distance_from(repo_path, manifest.be_commit_sha) if history else None
        if distance is None and not _git_sha_exists(repo_path, manifest.be_commit_sha):
            return Fallback(f"BE SHA {manifest.be_commit_sha} not found")
    if frontend_root and frontend_root.exists():
        if not relocated and not _git_sha_exists(frontend_root, manifest.fe_commit_sha):
            return Fallback(f"FE SHA {manifest.fe_commit_sha} not found")
    elif manifest.frontend_root:
        return Fallback("The stored graph holds a frontend, and none is given now")
    return manifest


def _load_stored_graph(db_path: Path, manifest: BuildManifest) -> _Work | Fallback:
    """The stored graph, in a database that stays open: what changes in the graph is changed in its rows at the end."""
    store = GraphStore(db_path)
    if not store.path.is_file():
        return Fallback("There is no stored graph")
    try:
        store.init_db()
        graph = store.read()
    except UnreadableDatabase:  # damage can lie anywhere in it
        store.close()
        return Fallback("The stored graph cannot be read")
    graph.open_links()  # each stage sees the links that it sees in a full build
    return _Work(graph, SymbolTable.of(graph.iter_nodes()), manifest, store)


def _find_changes(
    repo_path: Path,
    frontend_root: Path | None,
    work: _Work,
    scan: ScanContext,
    log: Log,
    disabled: AbstractSet[str] = frozenset(),
    ts_real_paths: bool = False,
    history: BuildHistory | None = None,
    now: Mapping[str, FileState] | None = None,
    *,
    for_a_question: bool = False,
    relocated: bool = False,
) -> _Changes | Fallback:
    """Source files that differ from what the stored build read, committed or not. ``now``: what is on the disk, where it is known."""
    stage("find_changes")
    manifest = work.manifest
    if manifest.read_files is None:
        return Fallback("The stored build did not record what it read of each file")
    waits, left, moves = waited_for(manifest) if for_a_question else None, dict[str, str](), frozenset[str]()
    folders = manifest.looked_for.changed_folders(repo_path)
    if waits is None and (folder := of_no_language(folders)) is not None:
        return Fallback(f"{folder} came, went or changed, and types are read there")
    if now is None:
        now = source_states(scan, repo_path, frontend_root, ts_real_paths, manifest.looked_for, manifest.read_files)
    noted().at_start = now
    if waits is not None:
        moves = settings_that_move(repo_path, manifest, now)
        moved = changed_sources(manifest.read_files, now)
        if cgo.binds(work.graph, repo_path, (*moved.added, *moved.modified, *moved.removed), c_or_settings=False):
            # C is done again with Go: as it is now, or the next build would take it for done and it is not
            waits |= frozenset().union(*(plugin.extensions for plugin in load_plugins() if plugin.id in cgo.LANGUAGES))
        now = without_what_is_left(manifest, now, waits, left, folders, moves)
        read_as_stored(work.store.path.parent, manifest, left, {"": repo_path})
    now = as_read_here(now)
    left |= dict.fromkeys(noted().as_before, "")
    changed, beside = changed_sources(manifest.read_files, now), changed_beside(manifest.read_files, now)
    looked_for = manifest.looked_for
    if (decides := decides_links(changed, looked_for.links) or asked(beside, looked_for.links)) is not None:
        return Fallback(f"{decides} changed, which decides links in files that did not")
    if (decides := python_settings_changed(repo_path, work.graph, looked_for, changed, beside)) is not None:
        return Fallback(f"{decides} changed what a Python project installs or tests, which decides links in files that did not")
    before, today = ({path: state.language for path, state in states.items() if state.language} for states in (manifest.read_files, now))
    programs = before | today
    be, fe = by_language(changed, before, today)
    looked_in = {language for language, _folder in folders if is_waited(language, waits)}
    whole = done_whole(
        repo_path, scan, disabled, _tracked_files(work.graph)[0], looked_for, changed, beside, programs, looked_in, work.graph
    )
    be_head = history.head if history else _git_rev_parse(repo_path)
    fe_head = _git_rev_parse(frontend_root) if frontend_root and frontend_root.exists() and manifest.fe_commit_sha else ""
    changes = _Changes(
        be,
        fe,
        be_head,
        whole_graph=any(asked(files, looked_for.whole_graph) for files in (changed, beside)),
        routes=any(asked(files, looked_for.routes) for files in (changed, beside)),
        ts_settings=any(asked(files, looked_for.ts_imports) for files in (changed, beside)),
        whole=whole,
        waits=waits,
        left=frozenset(left),
        moves=moves,
        taken=frozenset(chain(changed.added, changed.modified, beside.added, beside.modified)),
    )
    if waits is None:  # else a build of the whole graph is what nobody should wait for
        distance = None if relocated else _too_far_behind(repo_path, frontend_root, manifest, be_head, fe_head, history)
        # One changed source in a new checkout is still one parse, even in a one-file project.
        too_much = distance or (None if relocated and _changed_alone(changes) == 1 else _too_broad(changes, work.graph))
        if too_much is not None:
            return too_much
    log(f"Incremental: {_changed_alone(changes)} files changed (BE={be.total_count}, FE={fe.total_count})")
    if whole.files:
        log(f"Doing all {len(whole.files)} files of {', '.join(sorted(whole.languages))} again")
    return changes


def asked(changed: ChangedFileSet, looked_for: LookedFor) -> str | None:
    """A changed file whose text, or whose being there, one of these stages asked for."""
    read = (path for path in changed.modified if looked_for.reads(path))
    there = (path for path in changed.added + changed.removed if looked_for.asks_whether_exists(path))
    return next(chain(read, there), None)


def python_settings_changed(root: Path, graph: KnowledgeGraph, notes: RepoReads, *changed: ChangedFileSet) -> str | None:
    """A changed file that says how a Python project is installed or tested, where that is another way now: one came or went, or their
    text gives other import names, folders or tests. A new version or a new dependency gives the same."""
    for files in changed:
        if (moved := asked(ChangedFileSet(added=files.added, removed=files.removed), notes.python)) is not None:
            return moved
    came_or_went = next((path for files in changed for path in files.added + files.removed), None)
    if came_or_went is not None and not tests_say_the_same(root, notes):
        return came_or_went  # the first file, or the last, in a place where pytest looks
    edited = next((path for files in changed if (path := asked(files, notes.python)) is not None), None)
    if edited is None or says_the_same(root, (path for path in _tracked_files(graph)[0] if path.endswith((".py", ".pyi"))), notes):
        return None
    return edited


def decides_links(changed: ChangedFileSet, looked_for: LookedFor) -> str | None:
    """A changed file of git's that decides links of unchanged ones. A new or removed module is no such file: the cascade finds
    the files that import it. A ``setup.py`` is one, though it is a module too, and so is a ``_speedups.c`` that a Python file imports."""
    modules = [path for path in changed.added + changed.removed if _is_python_source(path) or _is_ts_source(path)]
    sources = [path for path in modules if not looked_for.reads(path)]
    others = ChangedFileSet(*([p for p in paths if p not in sources] for paths in (changed.added, changed.modified, changed.removed)))
    return asked(others, looked_for)


def done_whole(
    repo_path: Path,
    scan: ScanContext,
    disabled: AbstractSet[str],
    files: set[str],
    notes: RepoReads,
    changed: ChangedFileSet,
    beside: ChangedFileSet,
    programs: Mapping[str, str],
    looked_in: AbstractSet[str],
    graph: KnowledgeGraph,
) -> DoneWhole:
    """The languages that a change makes an update do whole: a source file of theirs changed, or one that their phases asked for
    (it may be in ``beside``), or a folder that they ``looked_in``. With each goes the language whose code it shares, for its names lead
    there: Go and C as `cgo.binds` says. ``files``: those of the stored ``graph``; ``programs``: as :func:`by_language`."""

    def is_of(plugin: LanguagePlugin, path: str) -> bool:
        return plugin.owns(path) or programs.get(path) == plugin.id

    plugins = [
        p
        for p in legacy_plans(repo_path, None, load_plugins(), disabled=set(disabled), scan=scan)[0].plugins
        if p.id not in UPDATED_BY_FILE
    ]
    paths = {*changed.added, *changed.modified, *changed.removed}
    told = {
        p.id
        for p in plugins
        if p.id in looked_in or any(asked(each, notes.languages.get(p.id, LookedFor())) is not None for each in (changed, beside))
    }
    hit = told | {p.id for p in plugins if any(is_of(p, path) for path in paths)}
    c_or_settings = not hit.isdisjoint(cgo.LANGUAGES - {"go"}) or "go" in told
    bound = cgo.LANGUAGES if not hit.isdisjoint(cgo.LANGUAGES) and cgo.binds(graph, repo_path, paths, c_or_settings) else frozenset[str]()

    def shares_with(plugin: LanguagePlugin) -> frozenset[str]:
        return plugin.shares_code_with | bound if plugin.id in bound else plugin.shares_code_with

    again = [p for p in plugins if p.id in hit or not hit.isdisjoint(shares_with(p))]
    unasked = told - {p.id for p in plugins if p.asks_settings_again}
    over = frozenset(p.id for p in again if p.id in unasked or not unasked.isdisjoint(shares_with(p)))

    def theirs(some: Iterable[str]) -> list[str]:
        return [path for path in some if any(is_of(p, path) for p in again)]

    ones = ChangedFileSet(added=theirs(changed.added), modified=theirs(changed.modified), removed=theirs(changed.removed))
    return DoneWhole(frozenset(p.id for p in again), frozenset(theirs(files | paths)), ones, over)


def by_language(changed: ChangedFileSet, before: Mapping[str, str], now: Mapping[str, str]) -> tuple[ChangedFileSet, ChangedFileSet]:
    """The changed Python files and the changed TS/JS. ``before`` and ``now``: the language of the files without an ending. One that has
    another language now is gone from the old one and new in the other."""
    there, here = {*changed.modified, *changed.removed}, {*changed.modified, *changed.added}

    def only(is_of: Callable[[str, str], bool]) -> ChangedFileSet:
        old, new = {p for p in there if is_of(p, before.get(p, ""))}, {p for p in here if is_of(p, now.get(p, ""))}
        return ChangedFileSet(added=sorted(new - old), modified=sorted(old & new), removed=sorted(old - new))

    return only(_is_python_source), only(_is_ts_source)


def _changed_alone(changes: _Changes) -> int:
    """The changed files, without a language that is done whole."""
    return changes.be.total_count + changes.fe.total_count


def _too_broad(changes: _Changes, graph: KnowledgeGraph) -> Fallback | None:
    """More than MAX_CHANGED_FILE_SHARE of the graph's files changed: a full build costs about the same. A language that is done
    whole does not count, for it costs the same in both."""
    file_count = sum(1 for n in graph.iter_nodes() if n.kind == NodeKind.FILE)
    count = _changed_alone(changes)
    if file_count > 0 and count / file_count > MAX_CHANGED_FILE_SHARE:
        return Fallback(f"{count}/{file_count} files changed ({count / file_count:.0%} > {MAX_CHANGED_FILE_SHARE:.0%})")
    return None


def _too_far_behind(
    repo_path: Path,
    frontend_root: Path | None,
    manifest: BuildManifest,
    be_head: str,
    fe_head: str,
    history: BuildHistory | None,
) -> Fallback | None:
    count = history.distance_from(repo_path, manifest.be_commit_sha) if history else None
    if count is None:
        count = _git_commit_count_between(repo_path, manifest.be_commit_sha, be_head)
    if count > MAX_COMMITS:
        return Fallback(f"BE {count} commits behind (>{MAX_COMMITS})")
    if frontend_root and frontend_root.exists() and manifest.fe_commit_sha and fe_head:
        count = _git_commit_count_between(frontend_root, manifest.fe_commit_sha, fe_head)
        if count > MAX_COMMITS:
            return Fallback(f"FE {count} commits behind (>{MAX_COMMITS})")
    return None


@dataclass(frozen=True)
class _Cascade:
    """Unchanged files needing resolution, and the subset needing fresh definitions. More join ``resolve`` when an import
    they read moves (:func:`_resolve_python_imports`)."""

    resolve: set[str]
    reparse: set[str]
    said: Mapping[str, _Said] = field(default_factory=dict)  # edited files whose readers are known by the names that the edit changed


class _Said(NamedTuple):
    """An edited file that says by name what others can see of the edit."""

    names: AbstractSet[str]  # what its own text says is something else now: who sees that is known
    imports: Mapping[str, str] | None  # what its imports resolved to before, by name


def _tracked_files(graph: KnowledgeGraph) -> tuple[set[str], set[str]]:
    """The stored graph's files, and the Python files among them."""
    files = [n for n in graph.iter_nodes() if n.kind == NodeKind.FILE]
    return {n.file_path for n in files}, {n.file_path for n in files if is_python(n)}


def _python_among(paths: set[str], graph: KnowledgeGraph) -> set[str]:
    """The Python files among those that did not change."""
    files = (graph.get_node(f"{path}:{path.rpartition('/')[2]}:{NodeKind.FILE}") for path in paths)
    return {node.file_path for node in files if node is not None and is_python(node)}


def _moved_imports(
    graph: KnowledgeGraph, changes: _Changes, ts_walk: KnowledgeGraph, ts_root: Path, ts_real_paths: bool
) -> tuple[set[str], set[str]]:
    """The TypeScript files with an import that leads elsewhere now, and those that asked for a folder near them and get another answer. An import leads where it led in the stored graph, unless a file
    came or went or a project setting changed: then all are looked up again."""
    if not changes.ts_settings:
        before = ts_file_paths(graph) if ts_real_paths else {node.file_path for node in frontend_files(graph, None)}
        if before == {node.file_path for node in frontend_files(ts_walk, None)}:
            return set(), set()
    stored = ts_alone(graph) if ts_real_paths else graph
    mount = f"{FRONTEND}/" if ts_real_paths else ""  # what the TS stages put before a path of the graph
    moved, asked = imports_that_move(stored, ts_walk, ts_root)
    return {path.removeprefix(mount) for path in moved}, {path.removeprefix(mount) for path in asked}


@dataclass(frozen=True)
class _TypeScript:
    """What a change of TypeScript files asks of the others."""

    importers: set[str] = field(default_factory=set)  # unchanged files to be read again
    quiet: dict[str, list[Node]] = field(default_factory=dict)  # changed files that show others what they did before -> their symbols


def _ts_importers(graph: KnowledgeGraph, changes: _Changes, moved: set[str], own: Path | None) -> _TypeScript:
    """The unchanged TypeScript files that import a changed one, directly or through others, and can see what changed in it
    (:mod:`pipeline.ts_shown`). What the tracer says of a file depends on that file and on what it reaches through imports, so
    no other file can have new links. ``moved``: files with an import that leads elsewhere now, so they show others something else.
    ``own``: the root of the repository's own TypeScript."""
    importers: dict[str, set[str]] = {}
    for edge in graph.get_edges(EdgeType.IMPORTS):
        source, target = graph.get_node(edge.source_id), graph.get_node(edge.target_id)
        if source is not None and target is not None and is_ts(source):
            importers.setdefault(target.file_path, set()).add(source.file_path)
    edits = _ts_edits(graph, set(changes.fe.modified) - moved, own) if own is not None else {}
    loud = _reached((changes.fe_paths | moved) - edits.keys(), importers)
    if own is None or not edits:
        return _TypeScript(loud - changes.fe_paths - moved, {})
    files = {node.file_path: node for node in graph.iter_nodes() if node.kind == NodeKind.FILE}
    text = functools.cache(lambda path: read_source(own / path))

    def shown(path: str) -> list[ts_shown.Statement]:
        parsed = parse_file(path, text(path))
        return ts_shown.statements(parsed.tree, parsed.source, component=parsed.code is not None)

    again = ts_shown.readers(
        {path: edit.offers for path, edit in edits.items()},
        {path: {other for other in those if other in files} - loud for path, those in importers.items()},
        lambda path, of: taken_from(files[path], of),
        lambda path: ts_shown.words(text(path).decode("utf-8", "replace")),
        shown,
        lambda path: unknown_packages(files[path]),
    )
    others = _reached({path for path, edit in edits.items() if edit.moved}, importers) - loud
    for path in (path for path, edit in edits.items() if edit.moved):
        passing = {path}
        while more := {o for o in others - passing if o in files and passes_everything_on(files[o], passing)}:
            passing |= more
        again |= {o for o in others if o in files and takes_every_export_of(files[o], passing)}
    gone = {i: path for path, edit in edits.items() for i in edit.gone}
    for edge in graph.iter_edges() if gone else ():
        user = graph.get_node(edge.source_id) if edge.target_id in gone else None
        if user is not None and user.file_path != gone[edge.target_id] and is_ts(user):
            again.add(user.file_path)
    return _TypeScript((loud | again) - changes.fe_paths - moved, {path: edit.symbols for path, edit in edits.items()})


def _reached(begin: set[str], importers: Mapping[str, set[str]]) -> set[str]:
    """These files, and those that import them, directly or through others."""
    reached = set(begin)
    todo = list(reached)
    while todo:
        found = importers.get(todo.pop(), set()) - reached
        reached |= found
        todo += found
    return reached


@dataclass(frozen=True)
class _TsEdit:
    """What an edit does to a TypeScript file."""

    symbols: list[Node]  # as they are now
    offers: AbstractSet[str]  # the names by which others know what changed
    gone: AbstractSet[str]  # the ids of symbols that are no more: that of a function inside another can hold its line
    moved: bool  # another symbol than before is exported


def _ts_edits(graph: KnowledgeGraph, edited: set[str], root: Path) -> dict[str, _TsEdit]:
    """The edited files that say by name what others can see of the edit."""
    symbols: dict[str, dict[str, bool]] = {path: {} for path in edited}  # id -> whether it is exported
    before: dict[str, list[str]] = {}
    unknown: dict[str, frozenset[str]] = {}
    for node in graph.iter_nodes():
        if node.file_path in symbols:
            symbols[node.file_path][node.id] = _is_exported(node)
            if node.kind == NodeKind.FILE:
                before[node.file_path] = (node.metadata or {}).get("shown") or []
                unknown[node.file_path] = unknown_packages(node)
    found = {}
    for path in sorted(edited):
        try:
            parsed, now = read_symbols(path, read_source(root / path))
        except OSError:
            continue
        component = parsed.code is not None
        offers = ts_shown.changed(
            before.get(path, []), parsed.tree, parsed.source, component=component, unknown=unknown.get(path, frozenset())
        )
        if ts_shown.EVERYBODY not in offers:
            gone = {i for i in symbols[path].keys() - {node.id for node in now} if not i.endswith(":File")}
            exported = {i for i, offered in symbols[path].items() if offered}
            found[path] = _TsEdit(now, offers, gone, exported != {node.id for node in now if _is_exported(node)})
    return found


def _is_exported(node: Node) -> bool:
    return bool((node.metadata or {}).get("exported"))


def _invalidate(work: SourceState, changes: _Changes, typescript: _TypeScript, repo_path: Path, log: Log) -> _Cascade:
    """Keep parsed definitions for tracked Python consumers, but recheck all their derived edges."""
    stage("cascade")
    graph = work.graph
    if changes.count:  # `_reanalyze_changed` draws them again
        unlink_requests(graph)
    old_defs = graph_definitions(graph, changes.be_paths)
    old_fields = {node.name for node in graph.iter_nodes() if node.kind == NodeKind.FIELD}
    tracked, tracked_py = _tracked_files(graph)
    edits = _python_edits(graph, changes, repo_path)
    before = graph.import_digests(edits.names)
    removed_ids = graph.remove_nodes_for_files(changes.paths)
    log(f"Removed {len(removed_ids)} nodes for changed files")
    removed = set(removed_ids)
    quiet = typescript.quiet.keys() | edits.names.keys()
    # What stands in an unchanged file of a language that is done whole comes back as it was: who has a link to it keeps that.
    back = changes.whole.files - {*changes.whole.changed.added, *changes.whole.changed.modified, *changes.whole.changed.removed}
    cascade = cascade_files(graph, {i for i in removed if (path := i.partition(":")[0]) not in quiet and path not in back} | edits.gone)
    cascade |= edits.seen_by & (tracked_py - changes.paths)
    cascade |= _name_cascade(graph, changes, old_defs, tracked, tracked_py - cascade, repo_path, work.words, log)
    cascade |= _field_cascade(changes, old_fields, tracked_py - cascade, repo_path, work.words)
    # Source cascade: unchanged files that read a changed file they need no edge into. Their imports were looked up
    # in a changed package (``from pkg import Cart`` follows pkg's re-export), or their calls were typed there
    # (``make().cart.total()`` reads ``cart: Cart`` in box.py) or through the imports of a file redone.
    changed = (changes.paths | changes.packages) - edits.names.keys()
    readers = graph.files_reading(changed)
    cascade |= typescript.importers
    # Reuse only when every dependent has a known Python parse. An edit of Python and TS/JS keeps the old budget.
    reuse = changes.fe.is_empty and cascade | readers <= tracked_py
    # With reuse, readers of a redone file's imports wait until those are resolved: most still bind what they bound.
    if reuse:
        readers = graph.files_importing_through(changed) | graph.files_typed_by(changes.paths - edits.names.keys())
    cascade |= readers
    reparse = set() if reuse else cascade
    if cascade:
        log(f"Cascade: {len(cascade)} additional files need re-resolution, {len(reparse)} need parsing")
    work.route_files = _invalidate_routes(graph, removed, cascade)
    if reparse:
        removed.update(node.id for node in graph.iter_nodes() if node.file_path in reparse)
    graph.remove_edges_for_sources(removed, recheck_files=cascade if reuse else None)
    work.symbols.remove_for_files(changes.paths | reparse)
    return _Cascade(cascade, reparse, {path: _Said(names, before[path]) for path, names in edits.names.items()})


@dataclass(frozen=True)
class _PythonEdits:
    """The edited Python files that say by name what others can see of the edit (:mod:`pipeline.py_shown`)."""

    names: dict[str, set[str]]  # file -> the names that stand for something else now
    gone: set[str]  # the ids of symbols that are no more: whoever has a link to one is read again
    seen_by: set[str]  # the files that can see one of them


def _python_edits(graph: KnowledgeGraph, changes: _Changes, root: Path) -> _PythonEdits:
    before: dict[str, list[str]] = {}
    ids: dict[str, set[str]] = {path: set() for path in changes.be.modified}
    for node in graph.iter_nodes():
        if node.file_path in ids:
            if node.kind != NodeKind.FIELD:  # found again after the file is parsed
                ids[node.file_path].add(node.id)
            if node.kind == NodeKind.FILE:
                before[node.file_path] = (node.metadata or {}).get("shown") or []
    names, gone = dict[str, set[str]](), set[str]()
    for path, held in ids.items():
        now = extract_file_symbols(root, path)
        if now is None or py_shown.EVERYBODY in (found := py_shown.changed(before.get(path, []), now[2])):
            continue
        names[path] = found
        gone |= {i for i in held - {node.id for node in now[0]} if not i.endswith(":File")}
    return _PythonEdits(names, gone, _who_can_see(graph, names, root) if any(names.values()) else set())


def _who_can_see(graph: KnowledgeGraph, edits: Mapping[str, AbstractSet[str]], root: Path) -> set[str]:
    """The Python files that come by a name to something that is another thing after these *edits*. Of each edit only those that the
    graph has as a reader of the edited file: whatever the call tracer looked into for a file is noted there, over all the files between
    them. The names say which of these readers the edit is nothing to."""
    files = {node.file_path: node for node in graph.iter_nodes() if node.kind == NodeKind.FILE and is_python(node)}
    alone: dict[str, dict[str, set[str]]] = {}  # file -> those that call a name of it which no import brings
    for edge in graph.get_edges(EdgeType.CALLS):
        if is_fuzzy(edge):
            user, (used, qualified, _) = edge.source_id.partition(":")[0], edge.target_id.rsplit(":", 2)
            alone.setdefault(used, {}).setdefault(user, set()).add(qualified.partition(".")[0])
    reading = {path: {reader for reader in readers if reader in files} for path, readers in graph.read_by().items()}

    @functools.cache
    def text(path: str) -> bytes:
        with suppress(OSError):
            return read_source(root / path)
        return b""  # it went with this edit

    readers = py_shown.Readers(
        reading,
        alone,
        lambda path: py_shown.imported_names(records(files.get(path))),
        text,
        lambda path: py_shown.statements(parse_tree(text(path))),
    )
    return set().union(*(readers.of(path, names) for path, names in edits.items()))


def _invalidate_routes(graph: KnowledgeGraph, removed: set[str], cascade: set[str]) -> set[str]:
    """Find all surviving declarations of routes whose outgoing edges are about to disappear.

    A route ID may be shared across files. Its node remembers just one file,
    but each handler owns a registration. Recover the other files before
    dropping the edges, without adding those files to call resolution.
    """
    routes = graph.get_edges(EdgeType.ROUTES_TO)
    # A handler may keep its ID but lose its registration. Drop the old
    # link now, since filtering dangling edges cannot catch that case.
    replaced = [edge for edge in routes if edge.target_id in removed]
    if replaced:
        graph.remove_edges(replaced)
    owners = {n.id for n in graph.iter_nodes() if n.kind in ROUTE_NODE_KINDS and n.file_path in cascade}
    owners.update(edge.source_id for edge in replaced)
    paths = {node.file_path for key in owners if (node := graph.get_node(key)) is not None}
    for edge in routes:
        if edge.source_id in removed or edge.source_id in owners:
            handler = graph.get_node(edge.target_id)
            if handler is not None:
                paths.add(handler.file_path)
    return paths


def cascade_files(graph: KnowledgeGraph, removed_node_ids: set[str]) -> set[str]:
    """Files whose imports, calls, value references or uses of a field targeted a removed symbol (one level, per D-03): they must be
    re-resolved. A link that this update derives again by itself is no reason to."""
    removed_symbol_ids = {nid for nid in removed_node_ids if not nid.endswith(":File")}
    if not removed_symbol_ids:
        return set()
    files: set[str] = set()
    for edge in graph.iter_edges():
        if edge.type in (EdgeType.IMPORTS, EdgeType.CALLS, EdgeType.REFERENCES, *ASIDE_EDGES) and edge.target_id in removed_symbol_ids:
            source = graph.get_node(edge.source_id)
            if source and source.file_path not in files and not is_derived(edge):
                files.add(source.file_path)
    return files


def _name_cascade(
    graph: KnowledgeGraph,
    changes: _Changes,
    old_defs: dict[str, set[Definition]],
    old_files: set[str],
    candidates: set[str],
    repo_path: Path,
    words: Directory,
    log: Log,
) -> set[str]:
    """Unchanged files that mention a name whose definitions changed.

    An import that now resolves, or a fuzzy call that is now ambiguous: the edge-keyed cascade cannot see these,
    because they had no edge into the changed files. The graph (its changed files' nodes already removed) says which
    imports can reach a changed module and which names each file binds itself (:class:`GraphBindings`).
    """
    added_or_gone = set(changes.be.added) | changes.be_gone
    present = changes.be_paths - changes.be_gone
    changed_names = changed_definition_names(old_defs, repo_path, present, added_or_gone, old_files)
    if not changed_names:
        return set()
    bindings = GraphBindings.of(graph, changed_names, changes.be_paths)
    names = changed_names.definitions | changed_names.modules | bindings.aliases
    can_say = words.that_can_say(names, candidates - changes.be_paths - bindings.importers, repo_path)
    named = files_mentioning(repo_path, changed_names, can_say | (candidates & bindings.importers) - changes.be_paths, bindings)
    if named:
        log(f"Name cascade: {len(named)} files mention {len(changed_names)} changed names")
    return named


def _field_cascade(changes: _Changes, old_fields: set[str], candidates: set[str], repo_path: Path, words: Directory) -> set[str]:
    """Unchanged files that read or set an attribute by a name that no field had so far: nobody asked whose it is."""
    names: set[str] = set()
    for path in changes.be_paths - changes.be_gone:
        try:
            names |= names_declared(parse_tree(read_source(repo_path / path)).root_node)
        except OSError:
            continue
    if not (fresh := names - old_fields):
        return set()
    use = re.compile(rf"\.\s*(?:{'|'.join(sorted(map(re.escape, fresh)))})\b")
    found = set()
    for path in words.that_can_say(fresh, candidates - changes.be_paths, repo_path):
        try:
            if use.search(read_source_text(repo_path / path)):
                found.add(path)
        except OSError:
            continue
    return found


def _reparse(
    work: SourceState,
    changes: _Changes,
    before: KnowledgeGraph | None,
    cascade: set[str],
    repo_path: Path,
    frontend_root: Path | None,
    ts_walk: KnowledgeGraph | None,
    scan: ScanContext,
    log: Log,
    disabled: AbstractSet[str],
    ts_real_paths: bool,
) -> None:
    """Update the file skeleton and parse only files whose definitions were invalidated."""
    # Also without a changed source file: the sizes of the other files change too.
    walk = _resync_structure(work, changes, repo_path, scan, log, disabled, ts_real_paths, ts_walk if ts_real_paths else None)
    if changes.whole.files:
        _redo_whole(work, changes.whole, before, walk, repo_path, scan, log, disabled)
    if not changes.be.is_empty:
        stage("parse")
        python = (changes.be_paths | _python_among(cascade, work.graph)) - changes.be_gone
        work.graph, symbols = parse_repo(work.graph, repo_path, changed_files=python)
        work.symbols.merge(symbols)
    if ts_walk is not None and frontend_root:
        _reparse_frontend(work, changes, cascade, frontend_root, ts_walk, log)


def _resync_structure(
    work: SourceState,
    changes: _Changes,
    repo_path: Path,
    scan: ScanContext,
    log: Log,
    disabled: AbstractSet[str],
    ts_real_paths: bool = False,
    ts_walk: KnowledgeGraph | None = None,
) -> KnowledgeGraph:
    """Returns the root repository's walk, as a full build has it before its language phases."""
    log("Refreshing tracked files and folders...")
    stage("walk")
    counted = _counted(work)
    root_walk = _root_walk(repo_path, scan, disabled, counted)  # the enabled plug-ins' files, as a full build walks
    fresh_walk, covered = _root_skeleton(root_walk, repo_path, scan, counted, ts_real_paths, ts_walk)
    fresh_walk.remove_nodes({node.id for node in fresh_walk.iter_nodes() if node.file_path in changes.left})
    for node in fresh_walk.iter_nodes():
        if node.file_path in changes.be_paths:
            work.graph.add_node(node)
    # Folder/File skeleton: rebuild from the walk (new folders, deleted files, non-source files).
    sync_stats = sync_file_structure(work.graph, fresh_walk, in_scope=lambda path: covered(path) and path not in changes.left)
    log(f"File structure synced: {sync_stats}")
    return root_walk


def _stored_part(graph: KnowledgeGraph, whole: DoneWhole) -> KnowledgeGraph:
    """What the graph holds of the languages that are done whole, before it is taken out."""
    nodes = {node.id: node for node in graph.iter_nodes() if node.file_path in whole.files}
    links = [edge for edge in graph.iter_edges() if edge.source_id in nodes]
    return KnowledgeGraph(nodes, links, kept={language: graph.kept[language] for language in whole.languages if language in graph.kept})


def _redo_whole(
    work: SourceState,
    whole: DoneWhole,
    before: KnowledgeGraph | None,
    walk: KnowledgeGraph,
    repo_path: Path,
    scan: ScanContext,
    log: Log,
    disabled: AbstractSet[str],
) -> None:
    """Languages with no phases for single files: a build's own phases, for these languages alone, and what they make put in the
    place of what the graph had. Every other language keeps its nodes and links."""
    [plan] = legacy_plans(
        repo_path, None, load_plugins(), disabled=set(disabled), scan=scan, log=log, root_languages=sorted(whole.languages)
    )
    anew = replace(plan, plugins=[p for p in plan.plugins if p.id in whole.told])  # its walk is that of both
    others = [p for p in plan.plugins if p.id not in whole.told]
    carried = RepoPlan(replace(plan.ctx, changed=whole.changed, before=before), others, full_walk=False)
    built = language_phases([anew, carried], walk_root=lambda _plan: walk)
    if before is not None and "go" in whole.languages and "c" not in whole.languages:
        cgo.take_over(before, built.graph)
    for node in built.graph.iter_nodes():
        if node.file_path in whole.files or work.graph.get_node(node.id) is None:  # the second: a package from outside
            work.graph.add_node(node)
    for edge in built.graph.iter_edges():
        source = built.graph.get_node(edge.source_id)
        if source is not None and source.file_path in whole.files:
            work.graph.add_edge(edge)
    others = {language: data for language, data in work.graph.kept.items() if language not in whole.languages}
    work.graph.kept = {**others, **built.graph.kept}
    work.symbols.merge(built.symtab)


def _counted(work: SourceState) -> dict[str, tuple[int, int]]:
    """Size and number of lines of every file that still is what the stored build read. None for a review, which has not
    compared them."""
    now = noted().at_start
    if not isinstance(work, _Work) or work.manifest.read_files is None or now is None:
        return {}
    then = work.manifest.read_files
    return {
        node.file_path: (node.size_bytes, node.line_count)
        for node in work.graph.iter_nodes()
        if node.kind == NodeKind.FILE and node.size_bytes is not None and node.line_count is not None
        if (state := now.get(node.file_path)) is not None and is_source(state) and state != MIXED
        if (read := then.get(node.file_path)) is not None and read.sha256 == state.sha256
    }


def _root_skeleton(
    walk: KnowledgeGraph,
    repo_path: Path,
    scan: ScanContext,
    counted: Mapping[str, tuple[int, int]],
    ts_real_paths: bool,
    ts_walk: KnowledgeGraph | None,
) -> tuple[KnowledgeGraph, Callable[[str], bool]]:
    """The File/Folder skeleton for the root repository's ``walk``, and the part of the graph it covers: all but a ``--frontend`` tree, or,
    when the graph holds the root's own TS/JS at real paths, all of it (that TS/JS walked, unless ``ts_walk`` is that already, and
    moved there too)."""
    if not ts_real_paths:
        return walk, in_backend_tree
    from pipeline.ts_real_paths import skeleton_at_real_paths

    if ts_walk is None:
        ts_walk = walk_ts_repo(repo_path, **scan.walk_kwargs("fe", repo_path), counted=counted)
    return skeleton_at_real_paths(walk, ts_walk), lambda _path: True


def _root_walk(repo_path: Path, scan: ScanContext, disabled: AbstractSet[str], counted: Mapping[str, tuple[int, int]]) -> KnowledgeGraph:
    """The root skeleton with the files of every enabled plug-in, as a full build walks it: a Python edit must not
    drop the files another language owns."""
    plan = legacy_plans(repo_path, None, load_plugins(), disabled=set(disabled), scan=scan)[0]
    language = language_of(repo_path, plan.plugins)
    return walk_repo(repo_path, extensions=plan.walk_extensions, counted=counted, language=language, **scan.walk_kwargs("be", repo_path))


def _frontend_reprocess(changes: _Changes, cascade: set[str]) -> set[str]:
    return (changes.fe_paths | {f for f in cascade if f.startswith("frontend/")}) - set(changes.fe.removed)


def _reparse_frontend(
    work: SourceState,
    changes: _Changes,
    cascade: set[str],
    frontend_root: Path,
    ts_walk: KnowledgeGraph,
    log: Log,
) -> None:
    log("Re-parsing changed TypeScript files...")
    files = _frontend_reprocess(changes, cascade)
    graph = work.graph
    for node in ts_walk.iter_nodes():
        if node.file_path in changes.fe_paths:
            graph.add_node(node)
    sync_file_structure(graph, ts_walk, in_scope=lambda path: not in_backend_tree(path))
    stage("parse")
    _forget_symbols(graph, files)
    work.graph, symbols = parse_ts_repo(graph, frontend_root, changed_files=files)
    work.symbols.merge(symbols)


def _forget_symbols(graph: KnowledgeGraph, files: set[str]) -> None:
    """Before files are read again: a stored graph has its nodes by id, a new one in the order of the text, and the call tracer
    gives a call to the first symbol of several on one line."""
    symbols = {n.id for n in graph.iter_nodes() if n.kind != NodeKind.FILE and n.file_path in files and n.id.startswith(f"{n.file_path}:")}
    graph.remove_nodes(symbols)


def _redo_own_typescript(
    work: SourceState, changes: _Changes, cascade: set[str], quiet: Mapping[str, list[Node]], root: Path, log: Log
) -> None:
    """The changed files of the repository's own TS/JS and those that import them, done as a full build does it: alone,
    under ``frontend/``, and then put at the real paths."""
    log("Redoing the repository's own TypeScript...")
    own = {node.file_path for node in work.graph.iter_nodes() if node.kind == NodeKind.FILE and is_ts(node)}
    files = (changes.fe_paths | (cascade & own)) - set(changes.fe.removed)
    mounted = {f"{FRONTEND}/{path}" for path in files}
    stage("parse")
    for symbol in chain.from_iterable(quiet.values()):  # so that the links of the files that are not read again lead there
        work.graph.add_node(symbol)
    graph = ts_alone(work.graph)
    _forget_symbols(graph, mounted)
    graph, symbols = parse_ts_repo(graph, root, changed_files=mounted)
    stage("resolve_imports")
    graph = resolve_ts_imports(graph, symbols, root, changed_files=mounted)
    stage("ts_trace_calls")
    asked_again = trace_ts_calls(graph, root, changed_files=mounted).get("asked_again", ())
    put_ts_back(work.graph, work.symbols, graph, symbols, files, {path.removeprefix(f"{FRONTEND}/") for path in asked_again})


def _resolve_python_imports(
    work: SourceState, files: set[str], repo_path: Path, held: Iterable[str], log: Log, said: Mapping[str, _Said]
) -> set[str]:
    """Resolve the imports of ``files`` and of each file that reads an import which now binds something else: to look up its
    own there (``from pkg import n``, and pkg takes n from a module that is new) or to type its calls; and of each that waits
    for a module which one of ``files`` loads now. Returns every file resolved. A reader of imports that did not move has nothing new to see: what it read beyond them is a source of
    its own (0018). ``held``: the files git holds. ``said``: edited files of which it is known who can see what their own text changed
    (:func:`_who_can_see`): of these only the names count that another file moved."""
    done: set[str] = set()
    while files:
        before = work.graph.import_digests(files)
        work.graph = resolve_imports(work.graph, work.symbols, repo_path, changed_files=files, files=held)
        after = work.graph.import_digests(files)
        by_name = {f: names for f in files & said.keys() if (names := _moved_by_others(said[f], after[f] or {}, repo_path / f))}
        moved = {f for f in files - said.keys() if before[f] is None or before[f] != after[f]}
        moved |= {f for f, names in by_name.items() if py_shown.EVERYBODY in names}
        loaded = {waits_for(module) for module in loaders(work.graph, files)}  # a file asked for it when nothing loaded it yet
        done |= files
        files = work.graph.files_importing_through(moved) | work.graph.files_typed_by(moved | loaded)
        files = (files | (_who_can_see(work.graph, by_name, repo_path) if by_name else set())) - done
        if files:
            log(f"Cascade: {len(files)} more files read an import that moved")
            work.route_files |= _invalidate_routes(work.graph, set(), files)
            work.graph.remove_edges_for_sources(set(), recheck_files=files)
    return done


def _moved_by_others(said: _Said, now: Mapping[str, str], path: Path) -> set[str]:
    """The names of an edited file that lead elsewhere since another file was edited with it, and the names of the file that say one."""
    before = said.imports or {}
    moved = {name for name in before.keys() | now.keys() if before.get(name) != now.get(name)}
    names = moved - said.names - {STAR}  # a star import moves by the file's own text alone: a module that comes or goes is another case
    return py_shown.along(names, py_shown.statements(parse_tree(read_source(path)))) if names else set()


def _reresolve(
    work: SourceState,
    changes: _Changes,
    invalid: _Cascade,
    repo_path: Path,
    frontend_root: Path | None,
    scan: ScanContext,
    log: Log,
) -> set[str]:
    """Re-resolve imports and calls of the changed and cascade files. Returns the unchanged files among them."""
    cascade = invalid.resolve
    if not changes.be.is_empty:
        log("Re-resolving Python imports and calls...")
        python = (changes.be_paths | _python_among(cascade, work.graph)) - changes.be_gone
        stage("resolve_imports")
        held = scan.walk_kwargs("be", repo_path)["files"]
        alone = not (changes.be.added or changes.be_gone or changes.packages)
        python = _resolve_python_imports(work, python, repo_path, held, log, invalid.said if alone else {})
        answers = None
        if checker.wanted() and "python" not in work.graph.unanswered:  # else it was asked about all of them just now
            stage("checker")
            answers, moved = ask_again(work.graph, repo_path, python)
            checker.note_answer(work.graph, "python", answers)
            if moved:
                log(f"Cascade: names of {len(moved)} more files lead elsewhere now")
                work.route_files |= _invalidate_routes(work.graph, set(), moved)
                work.graph.remove_edges_for_sources(set(), recheck_files=python | moved)
                python = _resolve_python_imports(work, python | moved, repo_path, held, log, {})
        cascade = cascade | (python - changes.be_paths)
        stage("trace_calls")
        work.graph = trace_calls(work.graph, work.symbols, repo_path, changed_files=python, answers=answers)
        if answers is not None:
            add_fields(work.graph, repo_path, answers, python)
        work.graph = collect_name_reads(work.graph, repo_path, changed_files=python)
    if (changes.ts_settings or not changes.fe.is_empty) and frontend_root:
        log("Re-resolving TypeScript imports and calls...")
        typescript = _frontend_reprocess(changes, cascade)
        stage("resolve_imports")
        work.graph = resolve_ts_imports(work.graph, work.symbols, frontend_root, changed_files=typescript)
        stage("ts_trace_calls")  # its own mark, so --profile shows the tracer's cost apart from Python's
        trace_ts_calls(work.graph, frontend_root, changed_files=typescript)
    return cascade


def _reanalyze_changed(
    work: SourceState,
    changes: _Changes,
    cascade: set[str],
    repo_path: Path,
    frontend_root: Path | None,
    log: Log,
    previous: PreviousNotes | None,
) -> None:
    """Scoped analysis stages: only over the changed and cascade files. Routes are found again in every file, also when only
    a file that is no source changed and the search for them read it (``package.json`` tells a Next app)."""
    stage("entry_points")
    routes_can_move = _routes_can_move(work, changes, repo_path)
    if routes_can_move:
        log("Re-detecting entry points...")
        if work.replay_routes:
            _forget_routes(work.graph)
        # The scope covers workflows and activities. Framework endpoints are found again in every file: a router mounted
        # with a prefix in one file moves the paths of routes declared in another.
        routes = None if work.replay_routes else changes.paths | work.route_files
        work.graph = detect_entry_points(work.graph, repo_path, changed_files=routes, frontend_root=frontend_root, previous=previous)
    if routes_can_move or changes.count:  # after any edit, for `_invalidate` took the requests' links out
        match_api_calls(work.graph)
    reanalyze = changes.paths | cascade
    if not reanalyze:
        return
    log("Running scoped analysis stages...")
    stage("heritage")
    work.graph = analyze_heritage(work.graph, work.symbols, repo_path, changed_files=reanalyze)
    stage("types")
    work.graph = analyze_types(work.graph, work.symbols, repo_path, changed_files=reanalyze)


def _routes_can_move(work: SourceState, changes: _Changes, repo_path: Path) -> bool:
    """Routes are in Python and TypeScript, or where a plug-in for a framework looks for them, and in files that the search asked for."""
    if changes.be_paths or changes.fe_paths or changes.routes or work.route_files:
        return True
    return bool(changes.whole.languages) and finds_routes_in(changes.whole.languages, repo_path)


def _forget_routes(graph: KnowledgeGraph) -> None:
    """All registrations, to find them again together: the same route may be declared in several files."""
    graph.remove_nodes({node.id for node in graph.iter_nodes() if node.kind in ROUTE_NODE_KINDS})
    graph.remove_edges_of_type(EdgeType.ROUTES_TO)


def _recompute_global(
    work: _Work,
    changes: _Changes,
    repo_path: Path,
    frontend_root: Path | None,
    log: Log,
    history: BuildHistory | None,
    coupled: list[Edge],
    *,
    relocated: bool = False,
) -> None:
    """Coupling and Layer 2, recomputed over the whole graph exactly as a full build computes them. ``coupled``: what the stored graph says
    of files that change together, which stays where git has not got the history (``NO_NET``)."""
    # Co-change coupling reads a sliding window of git history: any new commit, even one that touches no source
    # file, can change any pair (and cascade files lost their coupling edges). Recompute it over the whole window
    # (one `git log`) whenever HEAD moved; with HEAD unchanged the window and the result are the same.
    manifest = work.manifest
    if relocated or changes.count > 0 or changes.be_head != manifest.be_commit_sha:
        stage("coupling")
        work.graph.remove_edges_of_type(EdgeType.COUPLED_WITH)
        work.graph = detect_coupling(work.graph, repo_path, history=history)
        if history is not None and not history.is_read:
            there = work.graph.node_ids()
            for edge in coupled:
                if edge.source_id in there and edge.target_id in there:
                    work.graph.add_edge(edge)
    # Layer 2 (communities, processes, dead code) is recomputed from the final Layer-1 graph whenever anything
    # changed. A smart skip (edge delta <= 100) kept communities whose members had moved, lost memberships of
    # re-parsed symbols, and left dead-code marks stale until a full build. It costs about 3 s on a 50k-node graph.
    if changes.count > 0 or changes.whole_graph or changes.routes or changes.ts_settings:
        log("Recomputing graph-global stages (communities, processes, dead code)...")
        stage("layer2_prep")
        work.graph.clear_layer2()
        work.graph.canonicalize_order(normalize=True)
        stage("communities")
        work.graph = detect_communities(work.graph, repo_path)
        stage("processes")
        work.graph = detect_processes(work.graph, repo_path)
        stage("dead_code")
        work.graph = detect_dead_code(work.graph, repo_path, frontend_root=frontend_root)
    # Removing changed symbols' MEMBER_OF / STEP_IN_PROCESS edges can leave empty Community / Process nodes
    # whichever branch ran above.
    stage("storage_prep")
    orphan_c, orphan_p = work.graph.remove_orphan_layer2_nodes()
    if orphan_c or orphan_p:
        log(f"Removed {orphan_c} empty communities, {orphan_p} empty processes")


def _write_graph(work: _Work, log: Log) -> RowChanges:
    dangling, duplicates, externals = work.graph.normalize_for_storage()
    log(f"Not stored: {dangling} dangling and {duplicates} duplicate edges, {externals} unreferenced externals")
    stage("database")
    log("Writing what changed to the database...")
    changes = work.store.update(work.graph)
    log(f"Rows changed: {changes.summary()}")
    return changes


def _write_search_and_manifest(
    work: _Work,
    stale: frozenset[str],
    output_dir: Path,
    repo_path: Path,
    frontend_root: Path | None,
    scan: ScanContext,
    digest: str | None,
    log: Log,
    disabled: AbstractSet[str],
    ts_real_paths: bool = False,
    *,
    be_head: str | None,
    changes: _Changes,
    relocated: bool = False,
) -> None:
    """Search indexes and the build manifest, in the order a full build writes them."""
    # Text representations come from the final graph, as a full build makes them. Merging only changed files'
    # entries into the old file kept ghosts: re-detected communities and processes stayed searchable under old ids,
    # new folders were missing, and cascade files kept stale text.
    log("Updating search indexes...")
    stage("search_text")
    text_reprs = generate_text_representations(work.graph)
    log("Rebuilding BM25 index...")
    stage("search_index")
    write_search_indexes(
        work.graph,
        output_dir,
        text_reprs,
        build_bm25=build_bm25_index,
        source_roots=default_source_roots(repo_path, frontend_root),
        embedder="auto",
        stale=stale,
    )
    log("Writing build manifest...")
    stage("manifest")
    manifest = create_manifest(
        be_repo=repo_path,
        fe_repo=frontend_root,
        graph_node_count=work.graph.node_count,
        graph_edge_count=work.graph.edge_count,
        be_head=be_head,
    )
    manifest.checkers, manifest.unanswered = checker.answered(work.graph), checker.unanswered(work.graph)
    manifest.silent = [each for each in manifest.unanswered if each in work.manifest.unanswered]
    manifest.looked_for = noted().merge(work.manifest.looked_for)
    manifest.read_files = source_states(scan, repo_path, frontend_root, ts_real_paths, manifest.looked_for, work.manifest.read_files)
    if changes.waits is not None:
        manifest.read_files = without_what_is_left(work.manifest, manifest.read_files, changes.waits, {}, moves=changes.moves)
    _finish_manifest(
        manifest,
        work.manifest,
        output_dir,
        repo_path,
        frontend_root,
        scan,
        digest,
        disabled,
        ts_real_paths,
        None if relocated else changes.taken,
    )


def _finish_manifest(
    manifest: BuildManifest,
    previous: BuildManifest,
    output_dir: Path,
    repo_path: Path,
    frontend_root: Path | None,
    scan: ScanContext,
    digest: str | None,
    disabled: AbstractSet[str],
    ts_real_paths: bool,
    taken: AbstractSet[str] | None,
) -> None:
    """A new checkout records its own stamps, hidden files and texts. The other commit may not exist here."""
    manifest.path_filter = scan.fingerprint()
    manifest.languages_off = sorted(disabled)
    manifest.inputs_digest = digest
    manifest.read_files = as_noted(manifest.read_files or {}, {"": repo_path})
    manifest.as_before = sorted(noted().as_before)
    folders = {"": (repo_path, scan.scanner)}
    manifest.read_hidden = read_hidden(manifest.read_files, folders, previous, update=taken is not None)
    keep_texts(output_dir, manifest, folders, taken)
    if taken is not None:
        manifest.texts_of = previous.texts_of or previous.be_commit_sha
    manifest.ts_at_real_paths = ts_real_paths
    manifest.laid_over = previous.laid_over  # the files that did not change have it still
    manifest.excluded = previous.excluded
    manifest.listed = listed(scan.scanner, [repo_path, *([frontend_root] if frontend_root else [])])
    manifest.save(output_dir)
