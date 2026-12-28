"""The graphs that builds of a repository keep, for a review to start from.

`code-intel build`, and each question that brings its graph up to date, note the text of every file that they read. So of any commit it is
known which files differ from such a graph, whatever branch it was made on and with edits that nobody has committed."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path
from sqlite3 import DatabaseError

from code_intel.constants import EdgeType
from code_intel.db import GraphStore, UnreadableDatabase
from code_intel.freshness.made_here import MANIFEST, MadeHere
from code_intel.freshness.revisions import DATABASE, RevisionStore
from code_intel.graph import KnowledgeGraph
from code_intel.review.link_order import in_order
from pipeline import checker
from pipeline.fingerprint import BuildManifest, changed_beside, changed_sources, source_states
from pipeline.languages import load_plugins
from pipeline.repo_files import RepoReads
from pipeline.scan import build_scan_context, disabled_languages
from pipeline.ts_real_paths import ts_source

Loaded = tuple[KnowledgeGraph, RepoReads, bool]  # and whether it says who is dead, as a review finds it out: no build does


def kept_builds(
    state_dir: Path, root: Path, files: list[str], made_here: MadeHere, refuse: Callable[[str], None]
) -> Iterator[tuple[str, set[str], Callable[[], Loaded | None]]]:
    """For each graph kept in *state_dir* that was made here, and as a review makes one: its name, which *files* of the commit under *root* differ
    from what it read, those that are gone included, and what reads it; None where it went meanwhile. ``refuse`` hears of the others that
    were not made here."""
    if not state_dir.is_dir():
        return
    from pipeline import GRAPH_FORMAT  # read at call time, as `inputs_digest` does

    scan = build_scan_context(root)
    scan.scanner.holds(root, files)
    plugins = load_plugins()
    off = disabled_languages(scan, {plugin.id for plugin in plugins})
    typescript = ts_source(root, None, plugins, off, scan)[0].real_paths
    for path in RevisionStore(state_dir).reuse_order():
        if not made_here.holds_file(path / MANIFEST):
            refuse(path.name)
            continue
        manifest = BuildManifest.load(path)
        if (
            manifest is None
            or manifest.read_files is None
            or manifest.graph_format != GRAPH_FORMAT
            or manifest.path_filter != scan.fingerprint()
            or manifest.languages_off != sorted(off)
            or manifest.ts_at_real_paths != typescript  # it knows of no such file, or of none any more
            or manifest.laid_over
            or manifest.commits
            or manifest.frontend_root
            or manifest.unanswered
            or sorted(manifest.checkers) != checker.asked()
        ):
            continue
        now = source_states(scan, root, None, typescript, manifest.looked_for, manifest.read_files)
        apart = changed_sources(manifest.read_files, now), changed_beside(manifest.read_files, now)
        differ = {name for change in apart for name in (*change.added, *change.modified, *change.removed)} | {*manifest.as_before}

        def load(path: Path = path, notes: RepoReads = manifest.looked_for) -> Loaded | None:
            if not made_here.holds_file(path / DATABASE):
                refuse(path.name)
                return None
            graph = _read(path / DATABASE)
            return (graph, notes, False) if graph is not None else None

        yield path.name, differ, load


def _read(database: Path) -> KnowledgeGraph | None:
    """The stored graph as a review has it: its links in the order of a review, without what changes together and without what a build
    found out about the whole graph from joined links: communities, processes, and which code is not used."""
    store = GraphStore(database)
    if not database.is_file():
        return None
    try:
        store.init_db(read_only=True)
        graph = store.read()
        graph.remove_edges_of_type(EdgeType.COUPLED_WITH)
        graph.clear_layer2()
        as_reviewed(graph)
    except (OSError, UnreadableDatabase, DatabaseError, ValueError, KeyError, TypeError):  # a build can delete it now, and a disk damage it
        return None
    finally:
        store.close()
    return graph


def as_reviewed(graph: KnowledgeGraph) -> None:
    """What the store holds as a review builds it: a link for each call, in the order of a review."""
    graph.open_links()
    in_order(graph)
