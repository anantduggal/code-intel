"""Whether a stored graph already is what a build would produce: the same commit, the same inputs and the same files,
committed or not. The published one means nothing to do; a kept older one (a switch back to a commit built before, an edit
undone) only needs CURRENT pointed at it again. Every question asks this first, so nothing here loads the build itself."""

from __future__ import annotations

import functools
import hashlib
import os
import subprocess
from collections.abc import Callable, Iterable, Mapping, Sequence, Set
from dataclasses import dataclass
from pathlib import Path

from code_intel.freshness.made_here import MadeHere
from code_intel.freshness.revisions import DATABASE
from code_intel.freshness.seen import SAYS_THE_SAME, is_untouched
from code_intel.freshness.unreadable import asked_by_a_slow_one, place, without_what_cannot_be_read
from code_intel.profiling import stage
from code_intel.repo_config import ConfigError
from code_intel.workspace import Workspace
from pipeline import checker
from pipeline.file_state import FOLDER, MISSING, MIXED, UNREAD, FileState, as_read, is_source
from pipeline.fingerprint import (
    BuildManifest,
    ChangedFileSet,
    _git_rev_parse,
    changed_beside,
    changed_sources,
    listed,
    source_states,
    sources_digest,
)
from pipeline.git_head import WorktreeStatus, worktree_status
from pipeline.languages import load_plugins
from pipeline.languages.of_file import suffix, with_ending
from pipeline.repo_files import RepoReads, names_in, says_the_same
from pipeline.scan import ScanContext, Scanner, build_scan_context, disabled_languages, repo_scan_context
from pipeline.ts_file_walker import reads_its_own


def inputs_digest(
    scan: ScanContext, frontend_root: Path | None, no_language: tuple[str, ...] = (), *, relative_to: Path | None = None
) -> str:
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
    def location(path: Path) -> str:
        if relative_to is None:
            return str(path)
        real = path.resolve()
        return "project:" + real.relative_to(relative_to).as_posix() if real.is_relative_to(relative_to) else str(real)

    ts_part = location(frontend_root.resolve()) if frontend_root else "ts:own"
    h = hashlib.sha256()
    for part in (
        code_intel.__version__,
        f"graph-format-{GRAPH_FORMAT}",
        scan.fingerprint() or "",
        location(Path(source)) if source else "",
        ts_part,
        ",".join(sorted(no_language)),
        *checker.asked(),
    ):
        h.update(part.encode() + b"\0")
    h.update(config_bytes)
    return h.hexdigest()[:32]


def waited_for(manifest: BuildManifest) -> frozenset[str] | None:
    """What a question on this graph waits for: None for every change, where each language of the project says that its update is
    quick (``quick_update``). Else the endings of the files of those that say so."""
    built = {suffix(with_ending(path, state.language)) for path, state in (manifest.read_files or {}).items() if is_source(state)}
    plugins = load_plugins()
    if all(plugin.quick_update or built.isdisjoint(plugin.extensions) for plugin in plugins):
        return None
    return frozenset().union(*(plugin.extensions for plugin in plugins if plugin.quick_update))


def waits_for(path: str, language: str, endings: frozenset[str], looked_for: RepoReads, moves: Set[str] | None = None) -> bool:
    """Whether a question waits for an edit of this file, by :func:`waited_for`: a source file, or one that says where TypeScript imports
    lead (``package.json``) or that a stage over the whole graph reads (a workflow), for its update runs these anyway. ``language``: what
    the first line of one without an ending names. ``moves``: :func:`settings_that_move`, which need a build of the whole graph; None where
    that is not known, and any setting of Python may be one. A file that a language asked for whose update takes long waits with it."""
    if not endings or looked_for.links.reads(path) or (looked_for.python.reads(path) if moves is None else path in moves):
        return False
    if suffix(with_ending(path, language)) in endings:
        return True
    if asked_by_a_slow_one(path, looked_for):
        return False
    return any(notes.asks_whether_exists(path) for notes in (looked_for.ts_imports, looked_for.whole_graph, looked_for.python))


def settings_that_move(root: Path, manifest: BuildManifest, now: Mapping[str, FileState]) -> frozenset[str]:
    """The changed files that say how a Python project is installed or tested, where that is another way now: all of them, for only
    together do they say it."""
    stored, looked_for = manifest.read_files or {}, manifest.looked_for
    changed = changed_sources(stored, now), changed_beside(stored, now)
    paths = frozenset(path for files in changed for path in (*files.added, *files.modified, *files.removed))
    if not (asked := frozenset(filter(looked_for.python.asks_whether_exists, paths))):
        return asked
    from pipeline.package_names import says_the_same  # here: most questions find no such file changed

    came_or_went = any(path in asked for files in changed for path in (*files.added, *files.removed))
    sources = (path for path, state in now.items() if is_source(state) and path.endswith((".py", ".pyi")))  # as ``repo_tops``
    return asked if came_or_went or not says_the_same(root, sources, looked_for) else frozenset()


def is_waited(language: str, waits: frozenset[str] | None) -> bool:
    """Whether a question that waits for files of these endings waits for a folder that the language has looked into."""
    return waits is None or any(plugin.id == language and plugin.extensions <= waits for plugin in load_plugins())


def of_no_language(folders: Iterable[tuple[str, str]]) -> str | None:
    """One of the changed folders that no language alone has looked into, so that the whole graph can depend on it."""
    return next((folder for language, folder in folders if not language), None)


def without_what_is_left(
    manifest: BuildManifest,
    now: Mapping[str, FileState],
    waits: frozenset[str],
    left: dict[str, str],
    folders: Iterable[tuple[str, str]] = (),
    moves: Set[str] = frozenset(),
) -> dict[str, FileState]:
    """``now`` with every file that a question does not wait for as the stored build read it, so that the next build still sees
    what it has to do. ``left`` gets the changed ones of them that the graph's links depend on, and of the changed ``folders``.
    ``moves``: :func:`settings_that_move`."""
    stored, looked_for = manifest.read_files or {}, manifest.looked_for

    def waited(path: str, state: FileState) -> bool:
        a_source = is_source(state) or suffix(with_ending(path, state.language)) not in waits
        return a_source and waits_for(path, state.language, waits, looked_for, moves)

    sources = {ending for plugin in load_plugins() for ending in plugin.extensions}
    changed = changed_sources(stored, now), changed_beside(stored, now)
    for path in (path for files in changed for path in (*files.added, *files.modified, *files.removed)):
        state = now.get(path) or stored[path]
        if not waited(path, state) and (suffix(with_ending(path, state.language)) in sources or looked_for.includes(path)):
            left[path] = left.get(path, "") if path not in stored else ""  # of a new one that cannot be read there is a word already
    left |= {folder: "" for language, folder in folders if not is_waited(language, waits)}
    kept = {path: state for path, state in stored.items() if not waited(path, state)}
    return kept | {path: state for path, state in now.items() if waited(path, state)}


@dataclass(frozen=True)
class Compared:
    """A stored graph beside what a build would read now."""

    current: bool  # the graph is what a build would produce: same commit(s), same inputs, same files
    now: Mapping[str, FileState] | None = None  # by graph path; None where something else settled it


def compare(
    repo_path: Path,
    db_path: Path,
    frontend_root: Path | None,
    manifest: BuildManifest,
    digest: str | None,
    scan: ScanContext,
    head: str | None = None,
    *,
    own_typescript: Callable[[], bool],
    left: dict[str, str] | None = None,
) -> Compared:
    """Whether the stored graph already is what a build would produce: same commit(s), same inputs, same files.
    ``left``: for a question, which has not to wait for all that a build does. It gets the files that changed and are left to the next
    build (:func:`without_what_is_left`), the settings that say what they said, and the Python files that cannot be read now, with what the
    answer says of each. Nor does a question wait again for a type checker that gave no answer twice in a row, until
    something changes.

    Every file that the graph was made from is compared with what the stored build read of it (``source_states``), so
    whether the edits are committed makes no difference. The commit counts for the history: what changed together.
    ``own_typescript``: whether a build would read TypeScript of the repository itself now. Where the stored one read none, nothing else
    says that the first file of it came: a repository can hold some that no build reads, such as a minified bundle.
    """
    other = Compared(current=False)
    if not digest or manifest.inputs_digest != digest:
        return other
    silent = manifest.silent if left is not None else []
    if sorted([*manifest.checkers, *silent]) != checker.asked():  # one was asked and gave no answer: its links are missing
        return other
    if manifest.repo_root != str(repo_path.resolve()):  # the project was moved or copied, and the graph with it
        return other
    if not db_path.exists():
        return other
    waits = waited_for(manifest) if left is not None else None
    if waits is None and not _same_commits(repo_path, frontend_root, manifest, head):
        return other
    folders = manifest.looked_for.changed_folders(repo_path)
    if manifest.read_files is None or any(is_waited(language, waits) for language, _folder in folders):
        return other
    now = source_states(scan, repo_path, frontend_root, manifest.ts_at_real_paths, manifest.looked_for, manifest.read_files)
    counts: Mapping[str, FileState] = now
    if waits is not None and left is not None:
        counts = without_what_is_left(manifest, counts, waits, left, folders, settings_that_move(repo_path, manifest, now))
    if left is not None:
        counts = without_what_cannot_be_read(manifest, db_path.parent, counts, mounts(scan, repo_path, frontend_root), left)
    for changed in (changed_sources(manifest.read_files, counts), changed_beside(manifest.read_files, counts)):
        if changed.is_empty:
            continue
        if waits is None or left is None or not says_what_it_said(changed, manifest, counts, repo_path, scan.scanner):
            return Compared(current=False, now=now)
        left |= {path: SAYS_THE_SAME + as_read(counts[path]).sha256 for path in changed.modified}
    if not manifest.ts_at_real_paths and own_typescript():  # asked last: git's list is to be as young as the files that are compared
        return other
    # HEAD may have moved during the comparison, and a hit skips staging, where it would be noticed.
    return Compared(head is None or waits is not None or _git_rev_parse(repo_path) == head, now)


def says_what_it_said(changed: ChangedFileSet, manifest: BuildManifest, now: Mapping[str, FileState], root: Path, scanner: Scanner) -> bool:
    """Whether the changed files are settings that tell the stages over the whole graph all that they told them when it was built. Nothing
    else is another file, so these stages would do again what they did, and a question need not wait for it. The next build reads the files."""
    stored, sources = manifest.read_files or {}, {ending for plugin in load_plugins() for ending in plugin.extensions}
    names = functools.cache(lambda folder: names_in(scanner.files(root / folder)))

    def says_it(path: str) -> bool:
        states = [as_read(states[path]) for states in (stored, now)]
        if any(state in (MISSING, FOLDER, UNREAD, MIXED) or suffix(with_ending(path, state.language)) in sources for state in states):
            return False
        if (root / path).is_symlink():  # a stage leaves some links out, whatever the text behind them says
            return False
        try:
            data = (root / path).read_bytes()
        except OSError:
            return False
        is_that = hashlib.sha256(data).hexdigest() == states[1].sha256  # else it was written again since it was compared
        return is_that and says_the_same(manifest.looked_for, path, data, names)

    return not (changed.added or changed.removed) and all(map(says_it, changed.modified))


def _same_commits(repo_path: Path, frontend_root: Path | None, manifest: BuildManifest, head: str | None) -> bool:
    if (head if head is not None else _git_rev_parse(repo_path)) != manifest.be_commit_sha:
        return False
    if frontend_root and frontend_root.exists():
        return bool(manifest.fe_commit_sha) and _git_rev_parse(frontend_root) == manifest.fe_commit_sha
    return not manifest.fe_commit_sha


def mounts(scan: ScanContext, repo_path: Path, frontend: str | Path | None = None) -> dict[str, Path]:
    """Each repository of the build, by the beginning that its files have in the graph."""
    if _lists_several(scan):
        assert scan.config is not None
        return {repo.mount: repo.root for repo in Workspace.from_config(scan.config).repos}
    return {"": repo_path} | ({"frontend/": Path(frontend)} if frontend else {})


def repositories(
    repo_path: Path, frontend: str, exclude: tuple[str, ...], exclude_file: Path | None, config: Path | None, no_language: tuple[str, ...]
) -> dict[str, Path]:
    """:func:`mounts` of a build with these options."""
    try:
        return mounts(build_inputs(repo_path, frontend, exclude, exclude_file, config, no_language)[0], repo_path, frontend)
    except (ConfigError, subprocess.CalledProcessError):
        return {"": repo_path}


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


def _matching_workspace(root: Path, scan: ScanContext, candidates: Sequence[Path], digest: str, left: dict[str, str] | None) -> Path | None:
    """:func:`matching_revision` for several ``[[repos]]``. Any change builds all of them, so where one of their languages has no quick
    update a question waits for none."""
    assert scan.config is not None
    workspace = Workspace.from_config(scan.config)
    scans = workspace_scans(workspace, scan)
    commits = workspace_commits(workspace)
    for path in candidates:
        manifest = BuildManifest.load(path)
        if manifest is None or manifest.read_files is None or not (path / DATABASE).exists():
            continue
        if manifest.repo_root != str(root.resolve()):
            continue
        if (manifest.inputs_digest, manifest.path_filter) != (
            digest,
            workspace_fingerprint(workspace, scans),
        ):
            continue
        waits = waited_for(manifest) if left is not None and path == candidates[0] else None
        if waits is None and manifest.commits != commits:
            continue
        now = workspace_states(workspace, scans, manifest.looked_for, manifest.read_files)
        if left is not None and path == candidates[0]:
            now = without_what_cannot_be_read(manifest, path, now, {repo.mount: repo.root for repo in workspace.repos}, left)
        folders = manifest.looked_for.changed_folders(None)
        if waits is not None and left is not None:
            without_what_is_left(manifest, now, frozenset(), left, folders)
        elif folders or not (changed_sources(manifest.read_files, now).is_empty and changed_beside(manifest.read_files, now).is_empty):
            continue
        if _serves(path, root, published=path == candidates[0], for_a_question=left is not None):
            return path
    return None


def _serves(graph: Path, root: Path, *, published: bool, for_a_question: bool) -> bool:
    """Whether the files of a graph that fits are as its build wrote them. The ``published`` one serves unless it is known to be damaged, and
    ``for_a_question`` its files are not read again where one has found it up to date and nobody has written in it since. No question reads an
    older one, so nobody would have met what a disk did to it: it has to be known to be whole."""
    if published:
        return (for_a_question and is_untouched(graph)) or not MadeHere(root).is_damaged(graph)
    return MadeHere(root).is_whole(graph)


def _lists_several(scan: ScanContext) -> bool:
    return scan.config is not None and len(scan.config.repos) > 1


def git_answers(
    status: WorktreeStatus | None,
    repo_path: Path,
    frontend: str,
    exclude: tuple[str, ...],
    exclude_file: Path | None,
    config: Path | None,
    no_language: tuple[str, ...],
) -> bool:
    """Whether git says which files are the project's: in ``repo_path``, whose ``status`` it is, or in each of the ``[[repos]]`` that its settings list. The
    folder with such settings need be in no repository itself. Yes, too, where they cannot be read: the build says why."""
    if status is not None:
        return True
    try:
        scan, _ = build_inputs(repo_path, frontend, exclude, exclude_file, config, no_language)
    except ConfigError:
        return True
    return _lists_several(scan) and all(worktree_status(repo.path) is not None for repo in scan.config.repos)


def build_inputs(
    repo_path: Path,
    frontend: str,
    exclude: tuple[str, ...],
    exclude_file: Path | None,
    config: Path | None,
    no_language: tuple[str, ...],
    scanner: Scanner | None = None,
    *,
    relative_to: Path | None = None,
) -> tuple[ScanContext, str]:
    """How a build with these options reads the project, and the digest of what it reads beside the code."""
    scan = build_scan_context(repo_path, exclude, exclude_file, config, scanner)
    source = Path(frontend) if frontend and not _lists_several(scan) else None
    return scan, inputs_digest(scan, source, no_language, relative_to=relative_to)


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
            manifest is not None
            and manifest.inputs_digest == build_inputs(repo_path, frontend, exclude, exclude_file, config, no_language)[1]
        )
    except (ConfigError, subprocess.CalledProcessError):
        return False


def goes_by(
    manifest: BuildManifest,
    names: str | None,
    repo_path: Path,
    frontend: str,
    exclude: tuple[str, ...],
    exclude_file: Path | None,
    config: Path | None,
    no_language: tuple[str, ...],
    scanner: Scanner,
) -> bool:
    """Whether a build would now have these ``names`` from git (:func:`~pipeline.fingerprint.listed`), and the settings and, where a
    question waits for one, the commit of the build that ``manifest`` is of. ``scanner``: what has listed them for this."""
    scan, digest = build_inputs(repo_path, frontend, exclude, exclude_file, config, no_language)
    if digest != manifest.inputs_digest or names != listed(scanner, mounts(scan, repo_path, frontend).values()):
        return False
    if waited_for(manifest) is not None:
        return True
    if _lists_several(scan):
        assert scan.config is not None
        return manifest.commits == workspace_commits(Workspace.from_config(scan.config))
    return _same_commits(repo_path, Path(frontend) if frontend else None, manifest, None)


def read_of(manifest: BuildManifest, mounted: Mapping[str, Path]) -> dict[Path, FileState] | None:
    """What the build read, by its place on the disk. None where the graph lacks something without a file that says so: a build from
    before this was kept, or a type checker that is to be asked again."""
    if manifest.read_files is None or sorted([*manifest.checkers, *manifest.silent]) != checker.asked():
        return None
    return {place(path, mounted): state for path, state in manifest.read_files.items()}


def not_read(manifest: BuildManifest, mounted: Mapping[str, Path], scanner: Scanner) -> list[str]:
    """The files without an ending that no build read: the first line of one can name a language after an edit."""
    read = manifest.read_files or {}
    names = ((mount, root, name) for mount, root in mounted.items() for name in scanner.files(root) if not suffix(name))
    return [os.path.join(os.path.abspath(root), name) for mount, root, name in names if mount + name not in read]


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
    left: dict[str, str] | None = None,
    names: list[str] | None = None,
    scanner: Scanner | None = None,
) -> Path | None:
    """The first of ``candidates`` (stored graph directories) that already is what this build would produce, if any, and is whole.
    ``left``: see :func:`compare`; for the first of them, the published one. An older one has to fit as a whole.
    ``names`` gets what git listed for the comparison (:func:`~pipeline.fingerprint.listed`), when one of them fits.
    ``scanner`` lists the files and looks at each, once however many ask it: a question hands it on to the build that it starts.

    It runs before anything is locked, staged or copied. refresh() would find the published graph current too, but
    only after staging, and the build would then publish an identical copy.
    """
    stage("read_cache")
    if not candidates:  # nothing built yet
        return None
    try:
        scan, digest = build_inputs(repo_path, frontend, exclude, exclude_file, config, no_language, scanner)
        if _lists_several(scan):
            found = _matching_workspace(repo_path, scan, candidates, digest, left)
            if found is not None and names is not None:
                names.append(listed(scan.scanner, mounts(scan, repo_path, frontend).values()))
            return found
    except (ConfigError, subprocess.CalledProcessError):
        return None  # the build reports it
    if status is None:  # git gives no answer: nothing is known, and the build says so
        return None
    frontend_root = Path(frontend) if frontend else None
    sources: str | None = None

    @functools.cache
    def own_typescript() -> bool:  # as the build asks (:class:`~pipeline.ts_real_paths.TsSource`)
        off = disabled_languages(scan, {plugin.id for plugin in load_plugins()}, no_language)
        return frontend_root is None and "typescript" not in off and reads_its_own(repo_path, scan)

    for path in candidates:
        if sources is not None and not BuildManifest.can_be_of(path, sources):
            continue
        manifest = BuildManifest.load(path)
        if manifest is None or manifest.path_filter != scan.fingerprint():
            continue
        for_a_question = left if path == candidates[0] else None
        seen = compare(
            repo_path,
            path / DATABASE,
            frontend_root,
            manifest,
            digest,
            scan,
            status.head,
            own_typescript=own_typescript,
            left=for_a_question,
        )
        if seen.current and _serves(path, repo_path, published=path == candidates[0], for_a_question=left is not None):
            if names is not None:
                names.append(listed(scan.scanner, mounts(scan, repo_path, frontend).values()))
            return path
        sources = sources_digest(seen.now) if seen.now is not None else sources
    return None
