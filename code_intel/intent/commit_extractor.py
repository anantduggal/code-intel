"""Commit extraction pipeline — git log to intent records.

Parses git history, filters trivial commits, maps changed files to
structural graph symbols via KuzuDB, and batch-upserts enriched
IntentRecords to Pinecone.
"""

from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from code_intel.db import KuzuAdapter
from code_intel.intent.models import TRIVIAL_COMMIT_PATTERNS, IntentRecord
from code_intel.intent.store import IntentStore

logger = logging.getLogger(__name__)

# Maximum characters for enriched content (llama-text-embed-v2 context window)
_MAX_CONTENT_CHARS = 8000


@dataclass
class _CommitInfo:
    """Parsed git commit with message and file lists."""

    sha: str
    date: str
    author: str
    subject: str
    body: str
    file_paths: list[str] = field(default_factory=list)


def extract_commits(
    repo_path: Path,
    adapter: KuzuAdapter,
    store: IntentStore,
    max_commits: int = 500,
) -> int:
    """Extract intent records from git commit history and upsert to Pinecone.

    Pipeline:
    1. Parse git log into raw commit dicts
    2. Filter trivial commits (typos, wip, merge, bump, formatting, lint)
    3. Map changed files to structural graph symbol IDs via KuzuDB
    4. Build enriched IntentRecords with symbol context
    5. Batch upsert to Pinecone

    Args:
        repo_path: Absolute path to the repository root.
        adapter: KuzuAdapter for symbol lookup in the structural graph.
        store: IntentStore for Pinecone upsert.
        max_commits: Maximum number of commits to parse.

    Returns:
        Number of intent records upserted.
    """
    raw_commits = _parse_git_log(repo_path, max_commits)
    logger.info("Parsed %d commits from git log", len(raw_commits))

    records: list[IntentRecord] = []
    for commit in raw_commits:
        message = f"{commit.subject} {commit.body}".strip()

        if _is_trivial(message):
            continue

        symbol_ids = _map_changed_files_to_symbols(adapter, commit.file_paths)
        symbol_names = [sid.split(":")[-2] if ":" in sid else sid for sid in symbol_ids]

        content = _build_enriched_content(commit.subject, commit.body, symbol_names)

        record = IntentRecord(
            _id=f"commit:{commit.sha}",
            content=content,
            source_type="commit",
            commit_sha=commit.sha,
            pr_number=None,
            author=commit.author,
            date=commit.date,
            file_paths=commit.file_paths,
            symbol_ids=symbol_ids,
            annotation_type="",
            raw_text=message,
        )
        records.append(record)

    if not records:
        logger.info("No non-trivial commits to upsert")
        return 0

    total = store.upsert_batch(records)
    logger.info("Upserted %d intent records from commits", total)
    return total


def _parse_git_log(repo_path: Path, max_commits: int) -> list[_CommitInfo]:
    """Run git log and parse commit records with file lists.

    Uses the same subprocess pattern as pipeline/coupling.py:
    ``git log --no-merges --format=COMMIT<NUL>sha<NUL>date<NUL>author<NUL>subject<NUL>body --name-only``
    """
    cmd = [
        "git",
        "log",
        "--no-merges",
        "--format=COMMIT%x00%H%x00%aI%x00%aN%x00%s%x00%b",
        "--name-only",
        f"-n{max_commits}",
    ]

    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, FileNotFoundError):
        logger.warning("Failed to run git log in %s; returning empty list", repo_path)
        return []

    commits: list[_CommitInfo] = []
    current_sha = ""
    current_date = ""
    current_author = ""
    current_subject = ""
    current_body = ""
    file_paths: list[str] = []

    for line in result.stdout.splitlines():
        if line.startswith("COMMIT\x00"):
            # Flush previous commit
            if current_sha:
                commits.append(
                    _CommitInfo(
                        sha=current_sha,
                        date=current_date,
                        author=current_author,
                        subject=current_subject,
                        body=current_body,
                        file_paths=file_paths,
                    )
                )

            parts = line.split("\x00")
            current_sha = parts[1] if len(parts) > 1 else ""
            current_date = parts[2] if len(parts) > 2 else ""
            current_author = parts[3] if len(parts) > 3 else ""
            current_subject = parts[4] if len(parts) > 4 else ""
            current_body = parts[5].strip() if len(parts) > 5 else ""
            file_paths = []
        elif line.strip():
            file_paths.append(line.strip())

    # Flush last commit
    if current_sha:
        commits.append(
            _CommitInfo(
                sha=current_sha,
                date=current_date,
                author=current_author,
                subject=current_subject,
                body=current_body,
                file_paths=file_paths,
            )
        )

    return commits


def _is_trivial(message: str) -> bool:
    """Check if a commit message matches trivial patterns.

    Case-insensitive regex match against TRIVIAL_COMMIT_PATTERNS.
    """
    return any(pattern.search(message) for pattern in TRIVIAL_COMMIT_PATTERNS)


def _map_changed_files_to_symbols(adapter: KuzuAdapter, file_paths: list[str]) -> list[str]:
    """Map changed file paths to structural graph symbol IDs via KuzuDB.

    For each file path, queries KuzuDB for symbols defined in that file.
    Returns unique symbol IDs, capped at 50 per INTENT-003 metadata limits.
    """
    seen: set[str] = set()
    symbol_ids: list[str] = []

    for file_path in file_paths:
        try:
            rows = adapter.query(
                "MATCH (f:CodeNode {file_path: $path})-[r:CodeRelation {type: 'DEFINES'}]->(s:CodeNode) RETURN s.id",
                {"path": file_path},
            )
            for row in rows:
                sid = row[0]
                if sid not in seen:
                    seen.add(sid)
                    symbol_ids.append(sid)
        except Exception:  # noqa: BLE001 - a file missing from the graph (deleted, non-Python) has no symbols
            logger.debug("No graph symbols for %s", file_path, exc_info=True)
            continue

    return symbol_ids[:50]


def _build_enriched_content(subject: str, body: str, symbol_names: list[str]) -> str:
    """Build enriched content string for embedding.

    Combines commit subject + body + changed symbol names. This is what
    gets embedded by llama-text-embed-v2 server-side.

    Truncated to ~8K chars (llama-text-embed-v2 context window).
    """
    parts = [subject]
    if body:
        parts.append(body)
    if symbol_names:
        parts.append("Changed symbols: " + ", ".join(symbol_names))

    content = "\n\n".join(parts)
    if len(content) > _MAX_CONTENT_CHARS:
        content = content[:_MAX_CONTENT_CHARS]
    return content
