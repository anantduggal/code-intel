"""Build manifest persistence and change detection for incremental builds.

Provides:
- ``BuildManifest``: Dataclass capturing build state (commit SHAs, node/edge counts,
  symbol names) with JSON save/load to ``.code-intel/manifest.json``.
- ``ChangedFileSet``: Dataclass classifying files as added/modified/removed.
- Git helper functions for SHA validation.
- Source file filter functions reusing existing walker patterns.
- ``source_states`` and ``changed_sources``: what a build reads of each source file, and what differs from the last one.
- ``create_manifest``: Convenience factory from live build state.

Phase 44 (v1.3 Self-Healing Graph): Foundation for incremental builds.
"""

from __future__ import annotations

import functools
import hashlib
import json
import os
import subprocess
from collections.abc import Callable, Iterable, Mapping
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import pipeline
from code_intel.freshness.revisions import STATE_DIR
from pipeline.file_state import FOLDER, MISSING, MIXED, UNREAD, FileState, as_known, as_read, aside, file_state, is_source, stamp, was_read
from pipeline.file_walker import DEFAULT_EXTENSIONS, is_walked
from pipeline.git_head import damaged_branch
from pipeline.languages import all_extensions, load_plugins
from pipeline.languages.of_file import language_of, suffix
from pipeline.repo_files import RepoReads, folded
from pipeline.scan import ScanContext, Scanner, leads_out
from pipeline.ts_file_walker import is_ts_path

# ---------------------------------------------------------------------------
# BuildManifest
# ---------------------------------------------------------------------------


@dataclass
class BuildManifest:
    """Persisted build state enabling incremental rebuilds.

    Written to ``output_dir/manifest.json`` after every successful build.
    Loaded at build start when ``--incremental`` is passed.
    """

    be_commit_sha: str
    fe_commit_sha: str
    build_timestamp: str
    node_count: int
    edge_count: int
    # Include/exclude pattern set of the build (pipeline.scan); a different set forces a full rebuild.
    path_filter: str | None = None
    # The languages switched off, by a flag or the configuration; None when the build did not record them.
    languages_off: list[str] | None = None
    # The type checkers that answered, with their versions (:func:`pipeline.checker.answered`).
    checkers: list[str] = field(default_factory=list)
    # Those that were asked and gave no answer: the next update asks these first, about the whole project.
    unanswered: list[str] = field(default_factory=list)
    # Those of them that had given none to the build before either: a question does not wait for them again until something changes.
    silent: list[str] = field(default_factory=list)
    # The Python files that had a syntax error, by graph path: read as an earlier build read them, or not at all.
    as_before: list[str] = field(default_factory=list)
    # Digest of the names that git gave to the build (:func:`listed`). None where the build did not keep it.
    listed: str | None = None
    # The files whose changes were hidden from git (``git update-index --skip-worktree``, ``--assume-unchanged``) when their text in
    # ``read_files`` was read, by graph path. None when the build did not record them.
    read_hidden: list[str] | None = None
    # Files left out per pattern, by repo side ("be"/"fe").
    excluded: dict[str, dict[str, int]] = field(default_factory=dict)
    # Digest of the build's non-git inputs (tool version, config file, patterns, frontend, disabled
    # languages): an incremental build with the same commit, the same digest and the same files is a
    # no-op. None (older manifests) never matches.
    inputs_digest: str | None = None
    # Absolute roots of the repositories the graph was built from; the MCP tools run git there.
    repo_root: str | None = None
    frontend_root: str | None = None
    # Each repository's commit, by name, for a graph of several ([[repos]]).
    commits: dict[str, str] = field(default_factory=dict)
    # What the build read of each source file, by graph path (:func:`source_states`): the next incremental build
    # compares the files on disk with it. None when the build did not record it (an older one).
    read_files: dict[str, FileState] | None = None
    # The commit of the last build of the whole graph: git holds in it the texts that later updates left as that build read them.
    texts_of: str = ""
    # The other files its stages looked for (:class:`pipeline.repo_files.RepoReads`); those found are in read_files too.
    looked_for: RepoReads = field(default_factory=RepoReads)
    # The graph holds the root repository's own TS/JS at its real paths (pipeline.ts_real_paths); an incremental
    # build that would not falls back to a full one, and one that would re-walks that TS/JS too.
    ts_at_real_paths: bool = False
    # Something was laid over the links that our own rules make: the calls of an index (``--scip``).
    laid_over: bool = False
    # The GRAPH_FORMAT the graph was built in: the current one for a new manifest, None for one saved before formats
    # were recorded. An incremental build re-does only the changed files, so a graph of another format is rebuilt.
    graph_format: int | None = field(default_factory=lambda: pipeline.GRAPH_FORMAT)
    # Whether the build kept the sums of its files beside them (:func:`code_intel.freshness.made_here.keep_sums`), as each does that saves a
    # manifest now: where they are gone the graph is damaged. False for one from before.
    keeps_sums: bool = False

    def save(self, output_dir: Path) -> Path:
        """Write manifest to ``output_dir/manifest.json``. Returns the path."""
        path = output_dir / "manifest.json"
        data = asdict(replace(self, looked_for=RepoReads(), keeps_sums=True))
        path.write_text(json.dumps({**data, "looked_for": self.looked_for.to_json()}))
        (output_dir / _SOURCES).write_text(sources_digest(self.read_files) if self.read_files is not None else "")
        return path

    @classmethod
    def load(cls, output_dir: Path) -> BuildManifest | None:
        """The manifest in ``output_dir/manifest.json``, not to be changed: whoever asks for the same file next gets the same one.

        Returns None if the file is missing, unreadable, or contains invalid JSON.
        Graceful degradation: the caller should fall through to a full build.
        """
        global _loaded
        path = output_dir / "manifest.json"
        seen = stamp(path)
        if seen is None:
            return None
        if _loaded is not None and _loaded[0] == seen:
            return _loaded[1]
        manifest = cls._read(path)
        _loaded = (seen, manifest) if manifest is not None else None
        return manifest

    @classmethod
    def _read(cls, path: Path) -> BuildManifest | None:
        try:
            with open(path) as f:
                data = json.load(f)
            data.setdefault("graph_format", None)  # saved before formats were recorded: the graph may be any older shape
            if data.get("read_files") is not None:
                data["read_files"] = {path: FileState(*state) for path, state in data["read_files"].items()}
            data["looked_for"] = RepoReads.from_json(data.get("looked_for", {}))
            # Filter to known fields for forward compatibility
            return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        except (OSError, ValueError, TypeError, KeyError, AttributeError):  # gone, damaged, or JSON of another shape
            return None

    @staticmethod
    def can_be_of(output_dir: Path, sources: str) -> bool:
        """Whether the build there can have read the files that *sources* (:func:`sources_digest`) stands for. Its manifest, with
        thousands of files, need not be read for a no."""
        try:
            return (output_dir / _SOURCES).read_text() == sources
        except (OSError, ValueError):
            return True  # from before builds noted it, or damaged: its manifest says it

    def changed_since_build(self, graph_path: str, path: Path | None = None) -> bool | None:
        """Whether a source file was edited or deleted after this build read it; None when the build did not record it.
        ``path``: where the file is now, for a project that was moved since; without it, where the build found it."""
        stored = (self.read_files or {}).get(graph_path)
        if stored is None or (path is None and self.repo_root is None):
            return None
        if path is None:
            path = Path(self.repo_root or "", graph_path)
            if self.frontend_root and graph_path.startswith("frontend/") and _is_ts_source(graph_path, stored.language):
                path = Path(self.frontend_root, graph_path.removeprefix("frontend/"))
        now = file_state(path, stored)
        return now is None or now.sha256 != stored.sha256


#: The last manifest that was read, by its file's stamp: a question asks for the same one several times, a server at each question.
_loaded: tuple[tuple[int, int, int, int], BuildManifest] | None = None
_SOURCES = "sources.sha256"  # beside the manifest


def sources_digest(states: Mapping[str, FileState]) -> str:
    """One value for all that a build read of git's files. Where two differ, :func:`changed_sources` finds what does."""
    digest = hashlib.sha256()
    for path in sorted(p for p, state in states.items() if is_source(state)):
        digest.update(f"{path}\0{states[path].sha256}\n".encode("utf-8", "surrogateescape"))
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# ChangedFileSet
# ---------------------------------------------------------------------------


@dataclass
class ChangedFileSet:
    """Files changed since a build, classified by change type."""

    added: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)

    @property
    def is_empty(self) -> bool:
        """True when no files changed."""
        return not (self.added or self.modified or self.removed)

    @property
    def total_count(self) -> int:
        """Total number of changed files across all categories."""
        return len(self.added) + len(self.modified) + len(self.removed)


# ---------------------------------------------------------------------------
# Git helpers
# ---------------------------------------------------------------------------


def _git_rev_parse(repo_path: Path) -> str:
    """Get HEAD commit SHA for a repository; "" before its first commit."""
    result = subprocess.run(["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=repo_path, capture_output=True, text=True)
    if result.returncode != 1:  # 1: git answered that HEAD names no commit
        result.check_returncode()
    elif damage := damaged_branch(repo_path):
        raise RuntimeError(f"git cannot read the current branch of {repo_path}: {damage}")
    return result.stdout.strip()


def _git_sha_exists(repo_path: Path, sha: str) -> bool:
    """Verify a commit SHA exists in git history."""
    result = subprocess.run(
        ["git", "cat-file", "-t", sha],
        cwd=repo_path,
        capture_output=True,
        text=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "commit"


def _git_commit_count_between(repo_path: Path, old_sha: str, new_sha: str) -> int:
    """Count commits between two SHAs. Returns 999 on error (triggers fallback)."""
    try:
        result = subprocess.run(
            ["git", "rev-list", "--count", f"{old_sha}..{new_sha}"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
        return int(result.stdout.strip())
    except (subprocess.CalledProcessError, ValueError):
        return 999


# ---------------------------------------------------------------------------
# Source file filter functions
# ---------------------------------------------------------------------------


def _is_python_source(path: str, language: str = "") -> bool:
    """Whether a file is Python source: by its ending, or by the ``language`` that its first line names."""
    return language == "python" or suffix(path) == ".py"


def _is_ts_source(path: str, language: str = "") -> bool:
    """Whether a file can be TS/JS source: by its path, or by the ``language`` that its first line names. The walk also leaves out generated
    JavaScript, which only its content or the project's settings show."""
    return is_ts_path(path) or (language == "typescript" and "node_modules" not in path.split("/"))


# ---------------------------------------------------------------------------
# High-level API
# ---------------------------------------------------------------------------


def listed(scanner: Scanner, roots: Iterable[Path]) -> str:
    """A digest of the names that git gave for these repositories, and of those that it ignores, but for what a build itself writes."""

    def ignored(root: Path) -> list[str]:
        return sorted(name for name in scanner.ignored(root) if f"{STATE_DIR}/" not in name)

    names = {str(root.resolve()): (sorted(scanner.files(root)), ignored(root)) for root in roots if root.is_dir()}
    return hashlib.sha256(json.dumps(names, sort_keys=True).encode()).hexdigest()


def source_states(
    scan: ScanContext,
    repo_path: Path,
    frontend_root: Path | None,
    ts_at_real_paths: bool,
    looked_for: RepoReads,
    stored: Mapping[str, FileState] | None = None,
) -> dict[str, FileState]:
    """The state of every source file a build of these repositories reads, and of every other file its stages looked
    for, by graph path.

    The files are listed as the walkers list them: held by git or new and not ignored, kept by the patterns, on disk, and of a language
    some plug-in reads, or with a File node only, for its size and its number of lines (a workflow, a lock file). The root's
    own TS/JS counts when the graph holds it at its real paths. A file whose stamp is still the one in ``stored`` is not
    read. Raises when git cannot list the files.

    The other files are those of a name looked for, ignored by git or not, with one list for the whole tree. That list
    does not open a folder that git ignores, so a file looked for in vain in a folder without tracked files counts as
    ``MISSING`` (``extends`` of a generated ``.svelte-kit/tsconfig.json``). One behind a link that leads out of the
    repository, or one that git does not hold and no stage read, is ``UNREAD``, whatever it holds: it is not opened.
    """
    stored = stored or {}
    plugins = [p for p in load_plugins() if ts_at_real_paths or p.id != "typescript"]
    walked = DEFAULT_EXTENSIONS | all_extensions(plugins)
    readers = {ext: [p for p in plugins if ext in p.extensions] for ext in walked}
    program = functools.cache(language_of(repo_path, plugins))  # of a file without an ending
    programs = {"be": program}

    def reads_it(rel: str) -> bool:
        return any(p.owns(rel) for p in readers.get(suffix(rel), ())) or program(rel) is not None

    sides: list[tuple[str, Path, str, Callable[[str], bool], Callable[[str], bool]]] = [
        ("be", repo_path, "", reads_it, lambda rel: is_walked(rel, walked) or program(rel) is not None)
    ]
    if frontend_root is not None and frontend_root.exists():
        programs["fe"] = ts_program = functools.cache(language_of(frontend_root, [p for p in load_plugins() if p.id == "typescript"]))

        def is_ts(rel: str) -> bool:
            return _is_ts_source(rel, ts_program(rel) or "")

        sides.append(("fe", frontend_root, "frontend/", is_ts, is_ts))
    states: dict[str, FileState] = {}
    for side, root, mount, reads, has_node in sides:
        owned = functools.cache(reads)  # asked for the files of the last build and for those of git, mostly the same
        source, counted = scan.source_predicate(side, owned), scan.source_predicate(side, has_node)
        tracked = set(scan.scanner.files(root))
        folders = _folders(tracked)
        ignored = scan.scanner.ignored(root)
        listed = tracked | ignored  # when the build began: each list is made once
        untracked = ignored | {p.relative_to(root).as_posix() for p in looked_for.states if p.is_relative_to(root)}
        untracked |= {
            rel for p, state in stored.items() if p.startswith(mount) and not (owned(rel := p.removeprefix(mount)) and is_source(state))
        }
        # git lists no empty folder, and Python takes one for a package
        modules = looked_for.links.modules | looked_for.whole_graph.modules | looked_for.routes.modules
        asked = {path.removeprefix(mount) for path in modules if path.startswith(mount)}
        untracked |= {rel for rel in asked - folders if os.path.isdir(root / rel)}
        linked = set(leads_out(root, [rel for rel in untracked - tracked if looked_for.includes(rel)]))
        for rel in tracked | untracked:
            indexed = rel in tracked and source(rel)
            if not indexed and not looked_for.includes(rel, rel in tracked) and not (rel in tracked and counted(rel)):
                continue
            path, stored_state = root / rel, stored.get(mount + rel)
            touched = scan.scanner.touched(path)
            is_ignored = rel not in tracked and any(part in ignored for part in (rel, *_folders_above(rel)))
            if rel.endswith("/"):
                state = FOLDER
            elif path in looked_for.states:
                there = looked_for.states[path] is not None  # most were looked for in vain
                came = there and (path in looked_for.late or not _was_listed(rel, listed))
                state = _seen_by_all(looked_for, path, mount + rel, came, updated=bool(stored))
            elif rel in linked or (rel not in tracked and not looked_for.reads(rel, in_git=False)):
                state = FOLDER if rel not in linked and path.is_dir() else UNREAD if os.path.lexists(path) else None
            elif rel in tracked or was_read(stored_state, is_ignored):
                state = scan.scanner.state(path, as_read(stored_state))
            else:  # set aside, so that a stage is asked again once the file is no longer ignored
                state = aside(UNREAD, is_ignored) if path.is_file() else None
            if touched and not (looked_for.reads(rel, rel in tracked) and _same_text(root, rel, state)):
                state = MIXED  # which text a stage read is not known; settings that a tool only writes again are the same
            if state is None and not indexed and rel.rpartition("/")[0] not in folders:
                state = MISSING
            elif state is not None and state != UNREAD and not indexed and (owned(rel) or rel not in tracked):
                state = aside(state, is_ignored)
            if state is not None:
                if indexed and (language := programs[side](rel)) is not None:
                    state = state._replace(language=language)
                states[mount + rel.removesuffix("/")] = as_known(state, stored_state)
    return states


def _same_text(root: Path, rel: str, state: FileState | None) -> bool:
    """Whether the file still holds the text of ``state``. One that by now leads out of the repository is not opened."""
    if (known := as_read(state)) in (None, UNREAD) or leads_out(root, [rel]):
        return False
    now = file_state(root / rel)
    return now is not None and now.sha256 == known.sha256


def _was_listed(rel: str, listed: set[str]) -> bool:
    """Whether git's lists name the file, or cannot tell: they do not open an ignored folder, a link or another repository."""
    above = _folders_above(rel)
    names = {rel, *above, *(folder[:-1] for folder in above)}
    if ".." in rel.split("/") or not names.isdisjoint(listed):
        return True
    return not {folded(name) for name in names}.isdisjoint(folded(name) for name in listed)  # asked by another spelling


def _seen_by_all(reads: RepoReads, path: Path, graph_path: str, came: bool, updated: bool) -> FileState | None:
    """The state in which every stage saw a file that this build read, or ``MIXED``: the next update then sees a change,
    also when the file is by then what it was at first.

    A full build reads the text only after a stage first asked, but an earlier one may have listed the files without this
    one. An update leaves the links of unchanged files as they are, so it must have found the text at its start."""
    state, before = reads.states[path], (reads.at_start or {}).get(graph_path)
    if before is None:  # no stage had looked for it, or it was not there
        return MIXED if came and state != UNREAD else state
    if before in (MISSING, UNREAD):  # none to any stage before
        return state if state in (None, UNREAD) else MIXED
    known = as_read(before)
    if not updated or known == UNREAD:  # it was there, and nothing was made of its text
        return state
    return state if state is not None and known is not None and state.sha256 == known.sha256 else MIXED


def _folders_above(path: str) -> list[str]:
    """The folders around a file as git lists an ignored one: ``a/``, ``a/b/``."""
    return [path[: i + 1] for i, char in enumerate(path) if char == "/"]


def _folders(files: Iterable[str]) -> set[str]:
    """Every folder around one of the files, the root (``""``) too."""
    found = {""}
    for path in files:
        while (path := path.rpartition("/")[0]) not in found:
            found.add(path)
    return found


def changed_sources(stored: Mapping[str, FileState], now: Mapping[str, FileState]) -> ChangedFileSet:
    """What differs between two builds' files, of those git holds. A renamed file is one removed and one added, and so
    is one that joins or leaves git and was on disk all the time. One that changed while the build read it counts as added:
    what other files took from it is then looked up again too."""
    then, today = ({p: s for p, s in states.items() if is_source(s)} for states in (stored, now))
    return ChangedFileSet(
        added=sorted(p for p in today if then.get(p) in (None, MIXED)),
        modified=sorted(p for p, state in today.items() if then.get(p) not in (None, MIXED) and state.sha256 != then[p].sha256),
        removed=sorted(then.keys() - today.keys()),
    )


def changed_beside(stored: Mapping[str, FileState], now: Mapping[str, FileState]) -> ChangedFileSet:
    """What differs among the others, which a stage looked for; not one that joined or left git. A file looked for in
    vain counts as ``MISSING`` only while its folder holds no file of git's: that this ended is a change too. A folder that
    lost its last file, or got its first one, was there before and is now."""
    held = {p for states in (stored, now) for p, s in states.items() if is_source(s)}
    then, today = ({p: s.sha256 for p, s in states.items() if p not in held} for states in (stored, now))
    differs = sorted(p for p in then.keys() | today.keys() if then.get(p) != today.get(p))
    empty = aside(FOLDER, ignored=False).sha256
    if any(empty in (then.get(p), today.get(p)) for p in differs):
        filled = _folders(p for states in (stored, now) for p, s in states.items() if is_source(s))
        differs = [p for p in differs if p not in filled or {then.get(p), today.get(p)} != {empty, None}]
    absent = (None, MISSING.sha256)
    return ChangedFileSet(
        added=[p for p in differs if then.get(p) in absent],
        modified=[p for p in differs if then.get(p) not in absent and today.get(p) not in absent],
        removed=[p for p in differs if then.get(p) not in absent and today.get(p) in absent],
    )


def create_manifest(
    be_repo: Path,
    fe_repo: Path | None,
    graph_node_count: int,
    graph_edge_count: int,
    *,
    be_head: str | None = None,
) -> BuildManifest:
    """Build a manifest from live build state.

    Args:
        be_repo: Path to backend repository.
        fe_repo: Path to frontend repository (None or non-existent to skip).
        graph_node_count: Number of nodes in the built graph.
        graph_edge_count: Number of edges in the built graph.
        be_head: Commit used to read history. Later commits belong to the next update.

    Returns:
        A BuildManifest ready to be saved.
    """
    return BuildManifest(
        be_commit_sha=be_head if be_head is not None else _git_rev_parse(be_repo),
        fe_commit_sha=_git_rev_parse(fe_repo) if fe_repo and fe_repo.exists() else "",
        build_timestamp=datetime.now(UTC).isoformat(),
        node_count=graph_node_count,
        edge_count=graph_edge_count,
        repo_root=str(be_repo.resolve()),
        frontend_root=str(fe_repo.resolve()) if fe_repo and fe_repo.exists() else None,
    )


def resolve_repo_root(db_path: str | Path, explicit: str | Path | None = None) -> Path:
    """The repository a graph belongs to: ``explicit`` (``--repo`` / ``CODE_INTEL_REPO``) when given, else the project that it
    is of (:func:`code_intel.freshness.options.project_of`), else the folder above the database folder
    (``<repo>/.code-intel/graph.db``, or ``<repo>/.code-intel/graphs/<rev>/graph.db`` once revisions are published)."""
    from code_intel.freshness.options import project_of
    from code_intel.freshness.revisions import folder_of, resolve_graph, state_dir_of

    if explicit:
        return Path(explicit).expanduser().resolve()
    db = resolve_graph(Path(db_path).absolute())
    return (project_of(db) or folder_of(state_dir_of(db.resolve())).parent).resolve()
