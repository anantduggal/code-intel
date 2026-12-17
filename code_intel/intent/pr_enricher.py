"""PR enrichment pipeline — PR descriptions and review comments to intent records.

Extracts PR descriptions and review comments via the ``gh`` CLI, filters
trivial comments, and batch-upserts enriched IntentRecords to Pinecone.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path

from code_intel.intent.models import IntentRecord
from code_intel.intent.store import IntentStore

logger = logging.getLogger(__name__)

# Maximum characters for enriched content (llama-text-embed-v2 context window)
_MAX_CONTENT_CHARS = 8000

# Emoji-only pattern: strings consisting entirely of emoji codepoints and whitespace
_EMOJI_ONLY_RE = re.compile(
    r"^[\s"
    r"\U0001F600-\U0001F64F"  # emoticons
    r"\U0001F300-\U0001F5FF"  # symbols & pictographs
    r"\U0001F680-\U0001F6FF"  # transport & map
    r"\U0001F900-\U0001F9FF"  # supplemental symbols
    r"\U0001FA00-\U0001FA6F"  # chess symbols
    r"\U0001FA70-\U0001FAFF"  # symbols extended-A
    r"\U00002702-\U000027B0"  # dingbats
    r"\U0000FE00-\U0000FE0F"  # variation selectors
    r"\U0000200D"  # zero width joiner
    r"\U000020E3"  # combining enclosing keycap
    r"\U00002600-\U000026FF"  # misc symbols
    r"]+$"
)


def enrich_with_pr_data(
    repo_path: Path,
    store: IntentStore,
    commit_shas: list[str] | None = None,
    max_prs: int = 200,
) -> int:
    """Extract PR descriptions and review comments and upsert to Pinecone.

    Pipeline:
    1. Build commit-SHA-to-PR-number mapping via ``gh pr list``
    2. Optionally filter to specific commit SHAs
    3. Fetch full PR details for each unique PR
    4. Build IntentRecords for descriptions and non-trivial review comments
    5. Batch upsert to Pinecone

    Args:
        repo_path: Absolute path to the repository root.
        store: IntentStore for Pinecone upsert.
        commit_shas: Optional list of commit SHAs to filter to. If None, all PRs.
        max_prs: Maximum number of merged PRs to fetch.

    Returns:
        Number of intent records upserted.
    """
    mapping = _build_pr_mapping(repo_path, max_prs)
    if not mapping:
        logger.info("No PR mapping found; skipping PR enrichment")
        return 0

    # Filter to requested SHAs if provided
    if commit_shas is not None:
        sha_set = set(commit_shas)
        mapping = {sha: pr for sha, pr in mapping.items() if sha in sha_set}

    # Deduplicate: group SHAs by PR number
    pr_to_shas: dict[int, list[str]] = {}
    for sha, pr_number in mapping.items():
        pr_to_shas.setdefault(pr_number, []).append(sha)

    logger.info("Processing %d unique PRs from %d commit mappings", len(pr_to_shas), len(mapping))

    records: list[IntentRecord] = []
    for pr_number, shas in pr_to_shas.items():
        pr = _fetch_pr_details(repo_path, pr_number)
        if pr is None:
            continue

        primary_sha = shas[0]

        # PR description record
        desc_record = _build_pr_description_record(pr, pr_number, primary_sha)
        if desc_record is not None:
            records.append(desc_record)

        # PR review comment records
        review_records = _build_pr_review_records(pr, pr_number, primary_sha)
        records.extend(review_records)

    if not records:
        logger.info("No PR-related records to upsert")
        return 0

    total = store.upsert_batch(records)
    logger.info("Upserted %d intent records from PRs", total)
    return total


def _build_pr_mapping(repo_path: Path, max_prs: int) -> dict[str, int]:
    """Build a commit-SHA-to-PR-number mapping via ``gh pr list``.

    Returns:
        Dict mapping merge commit SHA to PR number.
    """
    cmd = [
        "gh",
        "pr",
        "list",
        "--state",
        "merged",
        "--limit",
        str(max_prs),
        "--json",
        "number,mergeCommit",
    ]

    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
    except FileNotFoundError:
        logger.warning("gh CLI not found; skipping PR enrichment")
        return {}
    except subprocess.CalledProcessError as exc:
        logger.warning("gh pr list failed (exit %d); skipping PR enrichment", exc.returncode)
        return {}

    try:
        prs = json.loads(result.stdout)
    except json.JSONDecodeError:
        logger.warning("Failed to parse gh pr list JSON output")
        return {}

    mapping: dict[str, int] = {}
    for pr in prs:
        merge_commit = pr.get("mergeCommit")
        if merge_commit and isinstance(merge_commit, dict):
            oid = merge_commit.get("oid", "")
            if oid:
                mapping[oid] = pr["number"]

    return mapping


def _fetch_pr_details(repo_path: Path, pr_number: int) -> dict[str, object] | None:
    """Fetch full PR details via ``gh pr view``.

    Returns:
        Dict with PR fields, or None on error.
    """
    cmd = [
        "gh",
        "pr",
        "view",
        str(pr_number),
        "--json",
        "body,comments,reviews,labels,title,author,mergedAt,files",
    ]

    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
    except (FileNotFoundError, subprocess.CalledProcessError) as exc:
        logger.warning("Failed to fetch PR #%d: %s", pr_number, exc)
        return None

    try:
        return json.loads(result.stdout)
    except json.JSONDecodeError:
        logger.warning("Failed to parse gh pr view JSON for PR #%d", pr_number)
        return None


def _is_trivial_pr_comment(text: str) -> bool:
    """Check if a PR comment is trivial and should be filtered out.

    Trivial per INTENT-008:
    - Less than 20 characters
    - LGTM (case-insensitive, with optional punctuation)
    - Starts with "nit:" (case-insensitive)
    - Emoji-only strings
    """
    stripped = text.strip()

    if len(stripped) < 20:
        return True

    if re.match(r"^lgtm[!.\s]*$", stripped, re.IGNORECASE):
        return True

    if re.match(r"^nit:", stripped, re.IGNORECASE):
        return True

    if _EMOJI_ONLY_RE.match(stripped):
        return True

    return False


def _build_pr_description_record(
    pr: dict[str, object],
    pr_number: int,
    sha: str,
) -> IntentRecord | None:
    """Build an IntentRecord for a PR description.

    Returns None if the PR has no title or body text (whitespace doesn't count).
    """
    title = str(pr.get("title", ""))
    body = str(pr.get("body", ""))
    if not body.strip() and not title.strip():
        return None

    content = f"{title}\n\n{body}" if body else title
    return IntentRecord(
        _id=f"pr_desc:{pr_number}",
        content=content[:_MAX_CONTENT_CHARS],
        source_type="pr_description",
        commit_sha=sha,
        pr_number=pr_number,
        author=_login(pr),
        date=str(pr.get("mergedAt", "")),
        file_paths=_file_paths(pr.get("files", [])),
        symbol_ids=[],
        annotation_type="",
        raw_text=(body or title)[:2048],
    )


def _build_pr_review_records(
    pr: dict[str, object],
    pr_number: int,
    sha: str,
) -> list[IntentRecord]:
    """Build IntentRecords for non-trivial PR review comments: issue-level comments first, then review submissions.

    Records are numbered across both, in order.
    """
    merged_at = str(pr.get("mergedAt", ""))
    return [
        IntentRecord(
            _id=f"pr_review:{pr_number}:{index}",
            content=body[:_MAX_CONTENT_CHARS],
            source_type="pr_review",
            commit_sha=sha,
            pr_number=pr_number,
            author=author,
            date=merged_at,
            file_paths=[],
            symbol_ids=[],
            annotation_type="",
            raw_text=body[:2048],
        )
        for index, (body, author) in enumerate(_review_texts(pr))
    ]


def _review_texts(pr: dict[str, object]) -> Iterator[tuple[str, str]]:
    """Yield (body, author login) for each non-trivial issue comment, then each non-trivial review."""
    for kind in ("comments", "reviews"):
        items = pr.get(kind, [])
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, dict):
                continue
            body = str(item.get("body", ""))
            if not _is_trivial_pr_comment(body):  # blank bodies too: they are under its minimum length
                yield body, _login(item)


def _login(item: dict[str, object]) -> str:
    """The login of a PR's or comment's author, as text; "" when there is no author object or no login key."""
    author = item.get("author", {})
    return str(author.get("login", "")) if isinstance(author, dict) else ""


def _file_paths(files: object) -> list[str]:
    """The paths in ``gh pr view --json files`` output: each entry's ``path``, else its ``filename``."""
    if not isinstance(files, list):
        return []
    paths = (entry.get("path", "") or entry.get("filename", "") for entry in files if isinstance(entry, dict))
    return [str(path) for path in paths if path]
