"""Detect change coupling from git history.

Pipeline stage: takes a KnowledgeGraph with File nodes (from Phase 2) and
analyzes git commit history to discover files that change together more often
than chance predicts. Creates COUPLED_WITH edges between co-changing file pairs.

Coupling score uses symmetric Jaccard: |A intersect B| / |A union B|.
Only pairs with jaccard >= threshold AND co_change_count >= min_co_changes
produce edges. Edge metadata includes jaccard_score, co_change_count,
sample_commits (up to 3), and last_co_change ISO date.
"""

from __future__ import annotations

import itertools
import logging
import re
import subprocess
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from code_intel.constants import EdgeType, NodeKind
from code_intel.graph import KnowledgeGraph
from code_intel.models import Edge
from pipeline.languages.of_file import is_python, suffix

logger = logging.getLogger(__name__)

# Keep the parents and committer time beside the author information. The two dates can differ.
LOG_FORMAT = "--format=COMMIT%x00%H%x00%aI%x00%aN%x00%P%x00%ct"
DEFAULT_COMMITS = 2000

# Bot author patterns to filter out
_BOT_AUTHOR_RE = re.compile(r"dependabot|renovate|github-actions|ci-bot", re.IGNORECASE)

# Generated file patterns to exclude from per-commit file lists
_GENERATED_FILE_PATTERNS = (
    "_pb2.py",
    "alembic/versions/",
    "docs/generated/",
    ".planning/",
)


@dataclass
class _CommitRecord:
    """Parsed git commit with file lists."""

    sha: str
    date: str
    author: str
    files: list[str]  # only .py files and those without an ending
    total_file_count: int  # All files in the raw commit (for bulk filtering)
    parents: str = ""
    committed: float | None = None


@dataclass
class BuildHistory:
    """The one history window for a staged build. Only a complete chain can replace rev-list."""

    head: str
    records: list[_CommitRecord] | None = None
    committed: float | None = None
    is_read: bool = False  # git gave commits of it, not so in a clone without its trees that may not fetch

    def distance_from(self, repo: Path, base: str) -> int | None:
        if not base or base == self.head:
            return None
        if self.records is None:
            self.records = _parse_git_log(repo, DEFAULT_COMMITS, self.head)
        expected = self.head
        for distance, record in enumerate(self.records):
            # --no-merges leaves gaps. A parent SHA alone also cannot prove the base object exists.
            if record.sha != expected:
                break
            if record.sha == base:
                return distance
            expected = record.parents
        return None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def detect_coupling(
    graph: KnowledgeGraph,
    repo_path: Path,
    max_commits: int = DEFAULT_COMMITS,
    min_co_changes: int = 3,
    coupling_threshold: float = 0.3,
    max_files_per_commit: int = 50,
    changed_files: set[str] | None = None,
    *,
    history: BuildHistory | None = None,
) -> KnowledgeGraph:
    """Analyze git history for file co-changes and create COUPLED_WITH edges.

    Args:
        graph: KnowledgeGraph with File nodes from Phase 2.
        repo_path: Absolute path to the repository root.
        max_commits: Maximum number of commits to analyze.
        min_co_changes: Minimum co-change count to create an edge.
        coupling_threshold: Minimum Jaccard score to create an edge.
        max_files_per_commit: Commits touching more files than this are
            filtered out (bulk commits like reformats).
        changed_files: If provided, only create edges for file pairs where
            at least one file is in this set. Unchanged file-pair couplings
            are preserved from the previous build.

    Returns:
        The same KnowledgeGraph enriched with COUPLED_WITH edges.
    """
    # Build lookup from graph's File nodes
    current_files: set[str] = set()
    file_path_to_node_id: dict[str, str] = {}
    for node in graph.iter_nodes():
        if node.kind == NodeKind.FILE and is_python(node):
            current_files.add(node.file_path)
            file_path_to_node_id[node.file_path] = node.id

    if not current_files:
        logger.warning("No File nodes in graph; skipping coupling detection")
        return graph

    # A branch without a commit had no history at the start of this build.
    if history is not None and not history.head:
        return graph
    # Parse and filter git history
    if history is not None and history.records is not None and max_commits == DEFAULT_COMMITS:
        raw_commits, history.records = history.records, None
    else:
        raw_commits = _parse_git_log(repo_path, max_commits, history.head if history else None)
    if history is not None and raw_commits:
        history.is_read = True
        history.committed = raw_commits[0].committed if raw_commits[0].sha == history.head else history.committed
    filtered_commits = _filter_commits(raw_commits, max_files_per_commit)

    # Build indexes and compute coupling
    file_to_commits, commit_to_files, commit_dates = _build_file_index(filtered_commits, current_files)
    couplings = _compute_coupling(file_to_commits, commit_to_files, commit_dates, min_co_changes, coupling_threshold)

    # Create COUPLED_WITH edges
    for file_a, file_b, jaccard, co_count, sample_shas, last_date in couplings:
        if changed_files is not None and file_a not in changed_files and file_b not in changed_files:
            continue
        graph.add_edge(
            Edge(
                source_id=file_path_to_node_id[file_a],
                target_id=file_path_to_node_id[file_b],
                type=EdgeType.COUPLED_WITH,
                confidence=jaccard,
                metadata={
                    "jaccard_score": round(jaccard, 4),
                    "co_change_count": co_count,
                    "sample_commits": sample_shas,
                    "last_co_change": last_date,
                },
            )
        )

    logger.info(
        "Created %d COUPLED_WITH edges from %d commits (%d after filtering)",
        len(couplings),
        len(raw_commits),
        len(filtered_commits),
    )

    return graph


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------


def _parse_git_log(repo_path: Path, max_commits: int, head: str | None = None) -> list[_CommitRecord]:
    """Run git log and parse commit records with file lists.

    Uses a single subprocess call with --name-only to get all file names per
    commit (no file type filter). Each commit's total_file_count reflects ALL
    files while the files list contains only .py files and those without an ending.
    """
    cmd = [
        "git",
        "log",
        "--no-merges",
        LOG_FORMAT,
        "--name-only",
        "-M100%",  # a file that was moved and edited in one commit counts under both names: to see it as one git opens every such file
        "--relative",  # paths relative to repo_path (a monorepo sub-root); no change at a git top level
        f"-n{max_commits}",
    ]
    if head:
        cmd.extend([head, "--"])  # read the history of the commit we checked, even during a checkout

    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        logger.warning("Failed to run git log in %s; skipping coupling detection", repo_path)
        return []
    return parse_log(result.stdout)


def parse_log(text: str) -> list[_CommitRecord]:
    """The commits in ``git log`` output written with ``LOG_FORMAT`` and ``--name-only``, in the order git printed them.

    A record keeps its ``.py`` files and those without an ending, and counts all of them. File lines are stripped and blank ones skipped. A commit
    whose sha is empty is dropped with its files, and so are lines before the first COMMIT line; a field the line lacks
    is ``""``.
    """
    commits: list[_CommitRecord] = []
    for fields, files in _commit_blocks(text):
        sha, date, author, parents, stamp = [*fields[1:6], "", "", "", "", ""][:5]
        if sha:
            py_files = [f for f in files if suffix(f) in ("", ".py")]  # which of those without an ending are Python, the graph says
            committed = float(stamp) if stamp.isascii() and stamp.isdigit() else None
            commits.append(_CommitRecord(sha, date, author, py_files, len(files), parents, committed))
    return commits


def _commit_blocks(text: str) -> Iterator[tuple[list[str], list[str]]]:
    """Each COMMIT line split on NUL, with the non-blank lines after it, stripped."""
    fields: list[str] | None = None
    files: list[str] = []
    for line in text.splitlines():
        if line.startswith("COMMIT\x00"):
            if fields is not None:
                yield fields, files
            fields, files = line.split("\x00"), []
        elif name := line.strip():
            files.append(name)
    if fields is not None:
        yield fields, files


def _filter_commits(commits: list[_CommitRecord], max_files_per_commit: int) -> list[_CommitRecord]:
    """Filter out bulk commits, bot authors, and commits with only generated files."""
    filtered: list[_CommitRecord] = []

    for commit in commits:
        # Filter bulk commits by total file count (all types, not just .py)
        if commit.total_file_count > max_files_per_commit:
            continue

        # Filter bot authors
        if _BOT_AUTHOR_RE.search(commit.author):
            continue

        # Remove generated files from .py list
        clean_files = [f for f in commit.files if not any(f.endswith(pat) if not pat.endswith("/") else pat in f for pat in _GENERATED_FILE_PATTERNS)]

        # Skip commits with no .py files after generated-file removal
        if not clean_files:
            continue

        filtered.append(
            _CommitRecord(
                sha=commit.sha,
                date=commit.date,
                author=commit.author,
                files=clean_files,
                total_file_count=commit.total_file_count,
            )
        )

    return filtered


def _build_file_index(
    commits: list[_CommitRecord],
    current_files: set[str],
) -> tuple[dict[str, set[str]], dict[str, list[str]], dict[str, str]]:
    """Build file-to-commits, commit-to-files, and commit-dates indexes.

    Only includes files that exist in current_files (the graph's File nodes).
    """
    file_to_commits: dict[str, set[str]] = defaultdict(set)
    commit_to_files: dict[str, list[str]] = {}
    commit_dates: dict[str, str] = {}

    for commit in commits:
        files_in_graph = [f for f in commit.files if f in current_files]
        if not files_in_graph:
            continue

        commit_to_files[commit.sha] = files_in_graph
        commit_dates[commit.sha] = commit.date

        for file_path in files_in_graph:
            file_to_commits[file_path].add(commit.sha)

    return dict(file_to_commits), commit_to_files, commit_dates


def _compute_coupling(
    file_to_commits: dict[str, set[str]],
    commit_to_files: dict[str, list[str]],
    commit_dates: dict[str, str],
    min_co_changes: int,
    coupling_threshold: float,
) -> list[tuple[str, str, float, int, list[str], str]]:
    """Compute coupling scores for file pairs that co-change frequently.

    Returns list of (file_a, file_b, jaccard, co_change_count, sample_commits,
    last_co_change) tuples sorted by jaccard descending.
    """
    # Count co-occurrences: for each commit, generate all pairs
    co_occur: dict[tuple[str, str], list[str]] = defaultdict(list)

    for sha, files in commit_to_files.items():
        if len(files) < 2:
            continue
        for file_a, file_b in itertools.combinations(sorted(files), 2):
            co_occur[(file_a, file_b)].append(sha)

    # Compute Jaccard for pairs meeting minimum co-change count
    results: list[tuple[str, str, float, int, list[str], str]] = []

    for (file_a, file_b), shared_shas in co_occur.items():
        co_count = len(shared_shas)
        if co_count < min_co_changes:
            continue

        set_a = file_to_commits[file_a]
        set_b = file_to_commits[file_b]
        jaccard = len(set_a & set_b) / len(set_a | set_b)

        if jaccard < coupling_threshold:
            continue

        # Sample commits: up to 3 most recent by date
        sorted_shas = sorted(shared_shas, key=lambda s: commit_dates.get(s, ""), reverse=True)
        sample_commits = sorted_shas[:3]
        last_co_change = commit_dates.get(sorted_shas[0], "")

        results.append((file_a, file_b, jaccard, co_count, sample_commits, last_co_change))

    # Sort by Jaccard descending for deterministic output
    results.sort(key=lambda r: (-r[2], r[0], r[1]))

    return results
