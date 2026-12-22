"""Build manifest persistence and git-based change detection for incremental builds.

Provides:
- ``BuildManifest``: Dataclass capturing build state (commit SHAs, node/edge counts,
  symbol names) with JSON save/load to ``.code-intel/manifest.json``.
- ``ChangedFileSet``: Dataclass classifying files as added/modified/removed/renamed
  from ``git diff --name-status`` output.
- Git helper functions for SHA validation and diff parsing.
- Source file filter functions reusing existing walker patterns.
- ``compute_changed_files``: High-level API combining diff + filtering.
- ``extract_symbol_names``: Extract sorted qualified names from a SymbolTable.
- ``create_manifest``: Convenience factory from live build state.

Phase 44 (v1.3 Self-Healing Graph): Foundation for incremental builds.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pipeline
from pipeline.file_walker import DEFAULT_EXTENSIONS  # noqa: F401 — available for future use
from pipeline.git_head import damaged_branch
from pipeline.symbol_table import SymbolTable
from pipeline.ts_file_walker import _TS_EXTENSIONS, _should_exclude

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
    symbol_names: list[str] = field(default_factory=list)
    pickle_checksum: str | None = None
    # Include/exclude pattern set of the build (pipeline.scan); a different set forces a full rebuild.
    path_filter: str | None = None
    # Files left out per pattern, by repo side ("be"/"fe").
    excluded: dict[str, dict[str, int]] = field(default_factory=dict)
    # Digest of the build's non-git inputs (tool version, config file, patterns, frontend, disabled
    # languages): an incremental build with the same commit, the same digest and a clean worktree is a
    # no-op. None (older manifests) never matches.
    inputs_digest: str | None = None
    # Absolute roots of the repositories the graph was built from; the MCP tools run git there.
    repo_root: str | None = None
    frontend_root: str | None = None
    # Graph paths (frontend ones under "frontend/") whose working-tree text differed from HEAD when this graph was
    # built: the graph holds their uncommitted edits, so the next incremental build must read them again.
    dirty_files: list[str] = field(default_factory=list)
    # The graph holds the root repository's own TS/JS at its real paths (pipeline.ts_real_paths); an incremental
    # build that would not falls back to a full one, and one that would re-walks that TS/JS too.
    ts_at_real_paths: bool = False
    # The GRAPH_FORMAT the graph was built in: the current one for a new manifest, None for one saved before formats
    # were recorded. An incremental build re-does only the changed files, so a graph of another format is rebuilt.
    graph_format: int | None = field(default_factory=lambda: pipeline.GRAPH_FORMAT)

    def save(self, output_dir: Path) -> Path:
        """Write manifest to ``output_dir/manifest.json``. Returns the path."""
        path = output_dir / "manifest.json"
        with open(path, "w") as f:
            json.dump(asdict(self), f)
        return path

    @classmethod
    def load(cls, output_dir: Path) -> BuildManifest | None:
        """Load manifest from ``output_dir/manifest.json``.

        Returns None if the file is missing, unreadable, or contains invalid JSON.
        Graceful degradation: the caller should fall through to a full build.
        """
        path = output_dir / "manifest.json"
        if not path.exists():
            return None
        try:
            with open(path) as f:
                data = json.load(f)
            data.setdefault("graph_format", None)  # saved before formats were recorded: the graph may be any older shape
            # Filter to known fields for forward compatibility
            return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})
        except (json.JSONDecodeError, TypeError, KeyError):
            return None


# ---------------------------------------------------------------------------
# ChangedFileSet
# ---------------------------------------------------------------------------


@dataclass
class ChangedFileSet:
    """Files changed between two git commits, classified by change type."""

    added: list[str] = field(default_factory=list)
    modified: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    renamed: list[tuple[str, str]] = field(default_factory=list)  # (old_path, new_path)

    @property
    def is_empty(self) -> bool:
        """True when no files changed."""
        return not (self.added or self.modified or self.removed or self.renamed)

    @property
    def total_count(self) -> int:
        """Total number of changed files across all categories."""
        return len(self.added) + len(self.modified) + len(self.removed) + len(self.renamed)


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
# Diff parsing
# ---------------------------------------------------------------------------


def _parse_git_diff_output(raw_output: str) -> ChangedFileSet:
    """Parse raw ``git diff --name-status`` output into a ChangedFileSet.

    Handles status codes: A (added), M (modified), D (deleted),
    R{score} (renamed), C{score} (copied, treated as added).
    """
    cfs = ChangedFileSet()
    for line in raw_output.strip().splitlines():
        if not line:
            continue
        parts = line.split("\t")
        status = parts[0]

        if status == "A":
            cfs.added.append(parts[1])
        elif status == "M":
            cfs.modified.append(parts[1])
        elif status == "D":
            cfs.removed.append(parts[1])
        elif status.startswith("R"):
            # R{score}\told_path\tnew_path
            cfs.renamed.append((parts[1], parts[2]))
        elif status.startswith("C"):
            # Copy — treat destination as added
            cfs.added.append(parts[2])

    return cfs


# ---------------------------------------------------------------------------
# Source file filter functions
# ---------------------------------------------------------------------------


def _is_python_source(path: str) -> bool:
    """Check if path is a Python source file (.py only).

    Per D-02: filter to .py only for BE change detection, not all
    DEFAULT_EXTENSIONS, because only .py files get parsed into the graph.
    """
    return Path(path).suffix == ".py"


def _is_ts_source(path: str) -> bool:
    """Check if path is a TS/TSX source file (matches walk_ts_repo filter).

    Uses _TS_EXTENSIONS and _should_exclude from ts_file_walker to stay
    consistent with the TS file walking patterns.
    """
    return Path(path).suffix in _TS_EXTENSIONS and not _should_exclude(path)


# ---------------------------------------------------------------------------
# High-level API
# ---------------------------------------------------------------------------


def compute_changed_files(
    repo_path: Path,
    old_sha: str,
    new_sha: str,
    filter_fn: Callable[[str], bool] | None = None,
) -> ChangedFileSet:
    """Compute changed files between two commits, optionally filtering by source type.

    Args:
        repo_path: Path to the git repository.
        old_sha: Starting commit SHA (from manifest).
        new_sha: Ending commit SHA (current HEAD).
        filter_fn: Optional predicate to filter file paths (e.g. _is_python_source).

    Returns:
        A ChangedFileSet with files classified by change type.
    """
    if old_sha == new_sha:
        return ChangedFileSet()

    result = subprocess.run(
        ["git", "diff", "--name-status", "-M", f"{old_sha}..{new_sha}"],
        cwd=repo_path,
        capture_output=True,
        text=True,
        check=True,
    )

    cfs = _parse_git_diff_output(result.stdout)

    if filter_fn is not None:
        cfs = ChangedFileSet(
            added=[f for f in cfs.added if filter_fn(f)],
            modified=[f for f in cfs.modified if filter_fn(f)],
            removed=[f for f in cfs.removed if filter_fn(f)],
            renamed=[(old, new) for old, new in cfs.renamed if filter_fn(new)],
        )

    return cfs


def worktree_changed_paths(repo_path: Path | None) -> list[str]:
    """Tracked paths whose working-tree text differs from HEAD, staged or not (untracked files are not scanned)."""
    if repo_path is None or not Path(repo_path).exists():
        return []
    try:
        out = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", "HEAD"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    return sorted({line for line in out.splitlines() if line})


def merge_worktree_changes(changes: ChangedFileSet, dirty: set[str], keep: Callable[[str], bool], root: Path, in_graph: set[str]) -> int:
    """Add ``dirty`` paths not already in ``changes``: modified, added or removed by what is on disk and in the graph.

    Returns how many paths were added.
    """
    known = {*changes.added, *changes.modified, *changes.removed, *(p for pair in changes.renamed for p in pair)}
    n = 0
    for path in sorted(dirty - known):
        if not keep(path):
            continue
        on_disk = (root / path).is_file()
        if on_disk:
            (changes.modified if path in in_graph else changes.added).append(path)
        elif path in in_graph:
            changes.removed.append(path)
        else:
            continue
        n += 1
    return n


def extract_symbol_names(symbol_table: SymbolTable) -> list[str]:
    """Extract sorted list of all qualified_name strings from a SymbolTable."""
    return sorted(qname for qname, _node in symbol_table.items())


def create_manifest(
    be_repo: Path,
    fe_repo: Path | None,
    graph_node_count: int,
    graph_edge_count: int,
    symbol_table: SymbolTable,
) -> BuildManifest:
    """Build a manifest from live build state.

    Args:
        be_repo: Path to backend repository.
        fe_repo: Path to frontend repository (None or non-existent to skip).
        graph_node_count: Number of nodes in the built graph.
        graph_edge_count: Number of edges in the built graph.
        symbol_table: SymbolTable for extracting qualified names.

    Returns:
        A BuildManifest ready to be saved.
    """
    return BuildManifest(
        be_commit_sha=_git_rev_parse(be_repo),
        fe_commit_sha=_git_rev_parse(fe_repo) if fe_repo and fe_repo.exists() else "",
        build_timestamp=datetime.now(UTC).isoformat(),
        node_count=graph_node_count,
        edge_count=graph_edge_count,
        symbol_names=extract_symbol_names(symbol_table),
        pickle_checksum=None,  # Phase 45 will populate this
        repo_root=str(be_repo.resolve()),
        frontend_root=str(fe_repo.resolve()) if fe_repo and fe_repo.exists() else None,
        dirty_files=worktree_changed_paths(be_repo)
        + [f"frontend/{p}" for p in (worktree_changed_paths(fe_repo) if fe_repo and fe_repo.exists() else [])],
    )


def resolve_repo_root(db_path: Path, explicit: str | Path | None = None) -> Path:
    """The repository a graph belongs to: ``explicit`` (``--repo`` / ``CODE_INTEL_REPO``) when given, else the root
    recorded in the build manifest next to the database when it still exists, else the folder above the database
    folder (``<repo>/.code-intel/graph.db``, or ``<repo>/.code-intel/graphs/<rev>/graph.db`` once revisions are
    published)."""
    from code_intel.freshness.revisions import resolve_graph, state_dir_of

    if explicit:
        return Path(explicit).expanduser().resolve()
    db = resolve_graph(Path(db_path))  # the manifest sits next to the published revision's database
    manifest = BuildManifest.load(db.parent)
    if manifest is not None and manifest.repo_root and Path(manifest.repo_root).is_dir():
        return Path(manifest.repo_root)
    return state_dir_of(db.resolve()).parent
