"""Whether a stored graph already is what a build would produce: the same commit, the same inputs and the same files,
committed or not. The published one means nothing to do; a kept older one (a switch back to a commit built before, an edit
undone) only needs CURRENT pointed at it again. Every question asks this first, so nothing here loads the build itself."""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

from code_intel.freshness.revisions import DATABASE
from code_intel.profiling import stage
from code_intel.repo_config import ConfigError
from code_intel.workspace import Workspace
from pipeline import checker
from pipeline.file_state import FileState
from pipeline.fingerprint import BuildManifest, _git_rev_parse, changed_beside, changed_sources, source_states
from pipeline.git_head import WorktreeStatus, worktree_status
from pipeline.repo_files import RepoReads
from pipeline.scan import ScanContext, build_scan_context, repo_scan_context


def inputs_digest(scan: ScanContext, frontend_root: Path | None, no_language: tuple[str, ...] = ()) -> str:
    """Digest of what a build reads besides the repo's commit: tool version, config file, patterns, options."""
    # a change in graph shape (pipeline.GRAPH_FORMAT) is a change of input, like a new tool version
    import code_intel
    from pipeline import GRAPH_FORMAT

    source = getattr(scan.config, "source", None) if scan.config is not None else None
    try:
        config_bytes = Path(source).read_bytes() if source else b""
    except OSError:
        config_bytes = b"unreadable"
    # Without --frontend a build looks for the repository's own TS/JS (pipeline.ts_real_paths), known before any file
    # is read: what it finds is fixed by the commit, and a language switched off changes --no-language or the config.
    # A graph from before builds looked has no "ts:own", so it is never kept as current.
    ts_part = str(frontend_root.resolve()) if frontend_root else "ts:own"
    h = hashlib.sha256()
    for part in (
        code_intel.__version__,
        f"graph-format-{GRAPH_FORMAT}",
        scan.fingerprint() or "",
        str(source or ""),
        ts_part,
        ",".join(sorted(no_language)),
        *checker.asked(),
    ):
        h.update(part.encode() + b"\0")
    h.update(config_bytes)
    return h.hexdigest()[:32]


def graph_is_current(
    repo_path: Path,
    db_path: Path,
    frontend_root: Path | None,
    manifest: BuildManifest,
    digest: str | None,
    scan: ScanContext,
    head: str | None = None,
    *,
    for_a_question: bool = False,
) -> bool:
    """True when the stored graph already is what a build would produce: same commit(s), same inputs, same files.
    ``for_a_question``: also one that lacks the answer of a type checker that gave none twice in a row. A build asks it each time, a
    question does not wait for it again until something changes.

    Every file that the graph was made from is compared with what the stored build read of it (``source_states``), so
    whether the edits are committed makes no difference. The commit counts for the history: what changed together.
    """
    if not digest or manifest.inputs_digest != digest:
        return False
    silent = manifest.silent if for_a_question else []
    if sorted([*manifest.checkers, *silent]) != checker.asked():  # one was asked and gave no answer: its links are missing
        return False
    if manifest.repo_root != str(repo_path.resolve()):  # the project was moved or copied, and the graph with it
        return False
    if not (db_path.exists() and (db_path.parent / "graph.pickle").exists()):
        return False
    if (head if head is not None else _git_rev_parse(repo_path)) != manifest.be_commit_sha:
        return False
    if frontend_root and frontend_root.exists():
        if not manifest.fe_commit_sha or _git_rev_parse(frontend_root) != manifest.fe_commit_sha:
            return False
    elif manifest.fe_commit_sha:
        return False
    if manifest.read_files is None or manifest.looked_for.changed_folder() is not None:
        return False
    now = source_states(scan, repo_path, frontend_root, manifest.ts_at_real_paths, manifest.looked_for, manifest.read_files)
    if not changed_sources(manifest.read_files, now).is_empty or not changed_beside(manifest.read_files, now).is_empty:
        return False
    # HEAD may have moved during the comparison, and a hit skips staging, where it would be noticed.
    return head is None or _git_rev_parse(repo_path) == head


def workspace_scans(workspace: Workspace, scan: ScanContext) -> dict[str, ScanContext]:
    """Each repository's patterns, all over the one scan of files."""
    assert scan.config is not None
    return {repo.name: repo_scan_context(scan.config, repo.spec, scan.scanner) for repo in workspace.repos}


def workspace_states(
    workspace: Workspace, scans: Mapping[str, ScanContext], looked_for: RepoReads, stored: Mapping[str, FileState] | None = None
) -> dict[str, FileState]:
    """:func:`pipeline.fingerprint.source_states` of every repository, by the path in the graph they share."""
    before: dict[str, dict[str, FileState]] = {repo.name: {} for repo in workspace.repos}
    for path, state in (stored or {}).items():
        if (repo := workspace.mount_of_path(path)) is not None:
            before[repo.name][path.removeprefix(repo.mount)] = state
    states: dict[str, FileState] = {}
    for repo in workspace.repos:
        own = source_states(scans[repo.name], repo.root, None, True, looked_for, before[repo.name])
        states |= {path: state for name, state in own.items() if workspace.mount_of_path(path := repo.mount + name) is repo}
    return states


def workspace_commits(workspace: Workspace) -> dict[str, str]:
    """Each repository's commit, "" before its first one. A build reads one whose branch git cannot read all the same, without
    its history, so that one has "" too: once it is repaired there is a commit, which is a change."""
    commits = {}
    for repo in workspace.repos:
        try:
            commits[repo.name] = _git_rev_parse(repo.root)
        except RuntimeError:
            commits[repo.name] = ""
    return commits


def workspace_fingerprint(workspace: Workspace, scans: Mapping[str, ScanContext]) -> str:
    """The manifest's ``path_filter``: every repository's name, mount and patterns. It never equals a single
    repository's pattern fingerprint, so an incremental single build over this graph falls back to a full build."""
    blob = "\n".join(f"{r.name}={r.mount}={scans[r.name].fingerprint() or ''}" for r in workspace.repos)
    return "repos:" + hashlib.sha256(blob.encode()).hexdigest()[:16]


def _matching_workspace(root: Path, scan: ScanContext, candidates: Sequence[Path], digest: str) -> Path | None:
    """:func:`matching_revision` for several ``[[repos]]``."""
    assert scan.config is not None
    workspace = Workspace.from_config(scan.config)
    scans = workspace_scans(workspace, scan)
    commits = workspace_commits(workspace)
    for path in candidates:
        manifest = BuildManifest.load(path)
        if manifest is None or manifest.read_files is None or not ((path / DATABASE).exists() and (path / "graph.pickle").exists()):
            continue
        if manifest.repo_root != str(root.resolve()):
            continue
        if (manifest.inputs_digest, manifest.path_filter) != (
            digest,
            workspace_fingerprint(workspace, scans),
        ) or manifest.commits != commits:
            continue
        now = workspace_states(workspace, scans, manifest.looked_for, manifest.read_files)
        if manifest.looked_for.changed_folder() is not None:
            continue
        if changed_sources(manifest.read_files, now).is_empty and changed_beside(manifest.read_files, now).is_empty:
            return path
    return None


def _lists_several(scan: ScanContext) -> bool:
    return scan.config is not None and len(scan.config.repos) > 1


def git_answers(
    repo_path: Path, frontend: str, exclude: tuple[str, ...], exclude_file: Path | None, config: Path | None, no_language: tuple[str, ...]
) -> bool:
    """Whether git says which files are the project's: in ``repo_path``, or in each of the ``[[repos]]`` that its settings list. The
    folder with such settings need be in no repository itself. Yes, too, where they cannot be read: the build says why."""
    if worktree_status(repo_path) is not None:
        return True
    try:
        scan, _ = _inputs(repo_path, frontend, exclude, exclude_file, config, no_language)
    except ConfigError:
        return True
    return _lists_several(scan) and all(worktree_status(repo.path) is not None for repo in scan.config.repos)


def _inputs(
    repo_path: Path, frontend: str, exclude: tuple[str, ...], exclude_file: Path | None, config: Path | None, no_language: tuple[str, ...]
) -> tuple[ScanContext, str]:
    """How a build with these options reads the project, and the digest of what it reads beside the code."""
    scan = build_scan_context(repo_path, exclude, exclude_file, config)
    return scan, inputs_digest(scan, Path(frontend) if frontend and not _lists_several(scan) else None, no_language)


def has_same_inputs(
    graph: Path,
    repo_path: Path,
    frontend: str,
    exclude: tuple[str, ...],
    exclude_file: Path | None,
    config: Path | None,
    no_language: tuple[str, ...],
) -> bool:
    """Whether the graph in the folder ``graph`` was built by this version and with these settings, so that only the code can
    have changed since."""
    manifest = BuildManifest.load(graph)
    try:
        return (
            manifest is not None and manifest.inputs_digest == _inputs(repo_path, frontend, exclude, exclude_file, config, no_language)[1]
        )
    except (ConfigError, subprocess.CalledProcessError):
        return False


def matching_revision(
    repo_path: Path,
    candidates: Sequence[Path],
    frontend: str,
    exclude: tuple[str, ...],
    exclude_file: Path | None,
    config: Path | None,
    no_language: tuple[str, ...],
    status: WorktreeStatus | None,
    *,
    for_a_question: bool = False,
) -> Path | None:
    """The first of ``candidates`` (stored graph directories) that already is what this build would produce, if any.
    ``for_a_question``: see :func:`graph_is_current`.

    It runs before anything is locked, staged or copied. refresh() would find the published graph current too, but
    only after staging, and the build would then publish an identical copy.
    """
    stage("read_cache")
    if not candidates:  # nothing built yet
        return None
    try:
        scan, digest = _inputs(repo_path, frontend, exclude, exclude_file, config, no_language)
        if _lists_several(scan):
            return _matching_workspace(repo_path, scan, candidates, digest)
    except (ConfigError, subprocess.CalledProcessError):
        return None  # the build reports it
    if status is None:  # git gives no answer: nothing is known, and the build says so
        return None
    frontend_root = Path(frontend) if frontend else None
    for path in candidates:
        manifest = BuildManifest.load(path)
        if manifest is None or manifest.path_filter != scan.fingerprint():
            continue
        if graph_is_current(repo_path, path / DATABASE, frontend_root, manifest, digest, scan, status.head, for_a_question=for_a_question):
            return path
    return None
