"""Inline comment extraction pipeline — tree-sitter AST to intent records.

Parses Python files for inline ``#`` comments using tree-sitter, merges
consecutive comment lines, filters trivial annotations, maps comments to
enclosing symbols in the graph, and batch-upserts IntentRecords to Pinecone.
"""

from __future__ import annotations

import logging
import re
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import tree_sitter_python
from tree_sitter import Language, Parser

from code_intel.db import GraphStore
from code_intel.intent.models import IntentRecord
from code_intel.intent.store import IntentStore
from code_intel.repo_top import has_commit
from pipeline.scan import read_file

logger = logging.getLogger(__name__)

PY_LANGUAGE = Language(tree_sitter_python.language())

# Maximum characters for enriched content (llama-text-embed-v2 context window)
_MAX_CONTENT_CHARS = 8000

# Trivial comment patterns per INTENT-006
_TRIVIAL_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"copyright", re.IGNORECASE),
    re.compile(r"license", re.IGNORECASE),
    re.compile(r"spdx", re.IGNORECASE),
    re.compile(r"^type:\s*ignore", re.IGNORECASE),
    re.compile(r"^noqa", re.IGNORECASE),
    re.compile(r"^pragma:\s*no\s*cover", re.IGNORECASE),
    re.compile(r"^fmt:\s*(off|on)", re.IGNORECASE),
    re.compile(r"^pylint:\s*disable", re.IGNORECASE),
]

# Bare TODO: just "TODO" or "TODO:" with <5 chars after the colon
_BARE_TODO_RE = re.compile(r"^TODO:?\s{0,4}\S{0,4}$", re.IGNORECASE)

# Annotation type prefixes
_ANNOTATION_PREFIXES = ["TODO", "FIXME", "HACK", "NOTE"]


def extract_comments(
    repo_path: Path,
    adapter: GraphStore,
    store: IntentStore,
    file_paths: list[str] | None = None,
) -> int:
    """Extract inline comments from Python files and upsert to Pinecone.

    Pipeline:
    1. Get file list from the graph or use provided paths
    2. Parse each file with tree-sitter for ``comment`` nodes
    3. Merge consecutive comment lines into single records
    4. Filter trivial comments (license, bare TODO, pragma, etc.)
    5. Map each comment to its enclosing symbol in the graph
    6. Tag annotation types (TODO, FIXME, HACK, NOTE)
    7. Git blame for commit SHA provenance
    8. Build IntentRecords and batch upsert

    Args:
        repo_path: Absolute path to the repository root.
        adapter: GraphStore for symbol lookup.
        store: IntentStore for Pinecone upsert.
        file_paths: Optional list of file paths to process. If None, queries graph.

    Returns:
        Number of intent records upserted.
    """
    if file_paths is None:
        file_paths = _get_python_files_from_graph(adapter)

    logger.info("Processing %d files for inline comments", len(file_paths))

    records = _records(repo_path, adapter, file_paths)
    if not records:
        logger.info("No non-trivial comments to upsert")
        return 0

    total = store.upsert_batch(records)
    logger.info("Upserted %d intent records from inline comments", total)
    return total


def take_back_hidden(
    hidden: Iterable[str], on_disk: tuple[Path, GraphStore], as_git_holds: tuple[Path, GraphStore], store: IntentStore
) -> None:
    """Of each of the *hidden* files, which have an edit that the user hides from git, delete the comments that only the edit has: an earlier
    upload read them from the disk. All projects share the index, and another one can say the same in a file by the same path: its record
    names a commit that is not here."""

    def of_this_project(commit: str) -> bool:
        return not commit.strip("0") or has_commit(on_disk[0], commit)  # zeros: git's word for a line that is in no commit

    for file in sorted(f for f in hidden if f.endswith(".py")):
        now, public = ({record.content for record in _records(*side, [file])} for side in (on_disk, as_git_holds))
        store.delete_saying(f"comment:{file}:", now - public, of_this_project)


def _records(repo_path: Path, adapter: GraphStore, file_paths: Iterable[str]) -> list[IntentRecord]:
    records: list[IntentRecord] = []
    for file_path in file_paths:
        raw_comments = _extract_file_comments(file_path, repo_path)
        for comment in raw_comments:
            text = comment["text"]

            if _is_trivial_comment(text):
                continue

            start_line: int = comment["start_line"]
            annotation_type = _detect_annotation_type(text)
            symbol_id = _find_enclosing_symbol(adapter, file_path, start_line)
            commit_sha = _blame_line(repo_path, file_path, start_line)

            # Build content with structural context for embedding
            if symbol_id:
                symbol_name = symbol_id.split(":")[-2] if ":" in symbol_id else symbol_id
                content = f"In {symbol_name}: {text}"
            else:
                content = text
            if len(content) > _MAX_CONTENT_CHARS:
                content = content[:_MAX_CONTENT_CHARS]

            record = IntentRecord(
                _id=f"comment:{file_path}:{start_line}",
                content=content,
                source_type="comment",
                commit_sha=commit_sha or "",
                pr_number=None,
                author="",
                date="",
                file_paths=[file_path],
                symbol_ids=[symbol_id] if symbol_id else [],
                annotation_type=annotation_type,
                raw_text=text[:2048],
            )
            records.append(record)

    return records


def _get_python_files_from_graph(adapter: GraphStore) -> list[str]:
    """Get all Python file paths from the structural graph."""
    try:
        rows = adapter.query("SELECT file_path FROM CodeNode WHERE kind = 'File' AND ends_with(file_path, '.py')")
        return [row[0] for row in rows if row[0]]
    except Exception as exc:  # noqa: BLE001 - best effort: with no file list there are no comments to mine
        logger.warning("Failed to query Python files from graph: %s", exc)
        return []


def _extract_file_comments(file_path: str, repo_path: Path) -> list[dict[str, Any]]:
    """Parse a Python file with tree-sitter and extract comment nodes.

    Merges consecutive comment lines (adjacent lines all starting with #)
    into single records.

    Returns:
        List of dicts with keys: text, start_line, end_line.
    """
    source = read_file(repo_path, file_path)
    if source is None:
        return []

    parser = Parser(PY_LANGUAGE)
    tree = parser.parse(source)

    # Collect all comment nodes with their line numbers
    raw_comments: list[tuple[int, str]] = []
    _walk_comments(tree.root_node, raw_comments)

    if not raw_comments:
        return []

    # Sort by line number
    raw_comments.sort(key=lambda c: c[0])

    # Merge consecutive comment lines
    merged: list[dict[str, Any]] = []
    i = 0
    while i < len(raw_comments):
        start_line = raw_comments[i][0]
        texts = [raw_comments[i][1]]
        end_line = start_line

        # Look ahead for consecutive lines
        j = i + 1
        while j < len(raw_comments) and raw_comments[j][0] == end_line + 1:
            texts.append(raw_comments[j][1])
            end_line = raw_comments[j][0]
            j += 1

        merged.append(
            {
                "text": "\n".join(texts),
                "start_line": start_line,
                "end_line": end_line,
            }
        )
        i = j

    return merged


def _walk_comments(node: Any, comments: list[tuple[int, str]]) -> None:
    """Walk tree-sitter AST and collect comment nodes.

    Strips leading ``# `` or ``#`` prefix from each comment line.
    """
    if node.type == "comment":
        text = node.text.decode("utf-8") if isinstance(node.text, bytes) else str(node.text)
        # Strip leading # (with optional space)
        if text.startswith("# "):
            text = text[2:]
        elif text.startswith("#"):
            text = text[1:]
        # tree-sitter lines are 0-indexed, we use 1-indexed
        comments.append((node.start_point[0] + 1, text))
    else:
        for child in node.children:
            _walk_comments(child, comments)


def _is_trivial_comment(text: str) -> bool:
    """Check if a comment is trivial and should be filtered out.

    Trivial per INTENT-006:
    - License headers (contains Copyright, License, SPDX)
    - Bare TODO without context (just "TODO" or "TODO:" with <5 chars after)
    - type: ignore, noqa, pragma: no cover, fmt: off/on, pylint: disable

    Accepts text with or without leading ``#`` prefix.
    """
    stripped = text.strip()
    if not stripped:
        return True

    # Check each line of a merged comment against trivial patterns
    for line in stripped.split("\n"):
        line = line.strip()
        # Strip leading # prefix if present (handles both raw and pre-stripped)
        if line.startswith("# "):
            line = line[2:]
        elif line.startswith("#"):
            line = line[1:]
        line = line.strip()

        if not line:
            continue

        # Check trivial patterns against each line
        for pattern in _TRIVIAL_PATTERNS:
            if pattern.search(line):
                return True

        # Check bare TODO
        if _BARE_TODO_RE.match(line):
            return True

    return False


def _detect_annotation_type(text: str) -> str:
    """Detect annotation type from comment text.

    Checks for TODO, FIXME, HACK, NOTE prefixes (case-insensitive).

    Returns:
        The annotation tag ("TODO", "FIXME", "HACK", "NOTE") or "" for plain comments.
    """
    upper = text.strip().upper()
    for prefix in _ANNOTATION_PREFIXES:
        if upper.startswith(prefix):
            return prefix
    return ""


def _find_enclosing_symbol(adapter: GraphStore, file_path: str, line: int) -> str | None:
    """Find the most specific enclosing symbol for a given line.

    Asks the graph for the smallest-range Function/Method/Class that
    contains the given line number.

    Returns:
        Symbol ID or None if at module level.
    """
    try:
        rows = adapter.query(
            "SELECT id FROM CodeNode WHERE file_path = :path AND start_line <= :line AND end_line >= :line "
            "AND kind IN ('Function', 'Method', 'Class') ORDER BY end_line - start_line, id LIMIT 1",
            {"path": file_path, "line": line},
        )
        return rows[0][0] if rows else None
    except Exception:  # noqa: BLE001 - best effort: a line that cannot be placed counts as module level
        logger.debug("Enclosing-symbol lookup failed for %s:%s", file_path, line, exc_info=True)
        return None


def _blame_line(repo_path: Path, file_path: str, line: int) -> str | None:
    """Git blame a single line to get the commit SHA that last modified it.

    Uses ``git blame -L {line},{line} --porcelain`` and parses the first
    line for the commit hash.

    Returns:
        40-char commit SHA, or None on error.
    """
    cmd = [
        "git",
        "blame",
        "-L",
        f"{line},{line}",
        "--porcelain",
        file_path,
    ]

    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError):
        return None

    # First line of porcelain output is: <sha> <orig_line> <final_line> [<num_lines>]
    first_line = result.stdout.split("\n", 1)[0]
    parts = first_line.split()
    if parts and len(parts[0]) == 40:
        return parts[0]
    return None
