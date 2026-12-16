"""Linear issue enrichment pipeline -- link PRs to Linear issues via 3-tier strategy.

Extracts Linear issues linked to GitHub PRs using three tiers:
  1. Explicit link (high confidence): attachments reverse lookup, PR body/comment scan, branch name
  2. Semantic search (medium confidence): issueSearch by PR title + description
  3. No match (logged): PR has no discoverable Linear issue

Uses raw httpx for Linear GraphQL API calls with backoff retry.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

import backoff
import httpx

from code_intel.intent.models import SOURCE_TYPE_LINEAR, EnrichmentResult, EnrichmentState, IntentRecord
from code_intel.intent.pr_enricher import _build_pr_mapping
from code_intel.intent.store import IntentStore

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Linear GraphQL API
# ---------------------------------------------------------------------------

_LINEAR_API = "https://api.linear.app/graphql"

# Maximum characters for enriched content (llama-text-embed-v2 context window)
_MAX_CONTENT_CHARS = 8000

# Maximum raw_text bytes (Pinecone metadata limit)
_MAX_RAW_TEXT_CHARS = 2048

# Branch name Linear issue ID pattern: must be at START of branch name
_BRANCH_ISSUE_RE = re.compile(r"^([A-Z]+-\d+)")

# Linear issue reference in text: URL or standalone identifier
_LINEAR_URL_RE = re.compile(r"linear\.app/[^\s/]+/issue/([A-Z]+-\d+)")
_LINEAR_ID_RE = re.compile(r"\b([A-Z]{2,}-\d+)\b")

# ---------------------------------------------------------------------------
# GraphQL queries (module-level constants)
# ---------------------------------------------------------------------------

_ATTACHMENTS_QUERY = """
query AttachmentsByUrl($url: String!) {
    attachments(filter: { url: { contains: $url } }) {
        nodes {
            id
            url
            issue {
                id
                identifier
                title
                description
                comments {
                    nodes {
                        body
                    }
                }
            }
        }
    }
}
"""

_ISSUE_SEARCH_QUERY = """
query IssueSearch($query: String!, $first: Int) {
    issueSearch(query: $query, first: $first) {
        nodes {
            id
            identifier
            title
            description
            comments {
                nodes {
                    body
                }
            }
        }
    }
}
"""

_ISSUE_BY_IDENTIFIER_QUERY = """
query IssueByIdentifier($identifier: String!) {
    issues(filter: { identifier: { eq: $identifier } }) {
        nodes {
            id
            identifier
            title
            description
            comments {
                nodes {
                    body
                }
            }
        }
    }
}
"""


# ---------------------------------------------------------------------------
# GraphQL helper with retry
# ---------------------------------------------------------------------------


@backoff.on_exception(
    backoff.expo,
    (httpx.HTTPStatusError, httpx.ConnectError),
    max_tries=3,
    jitter=backoff.full_jitter,
)
def _linear_query(
    client: httpx.Client,
    query: str,
    variables: dict[str, object] | None = None,
) -> dict[str, Any]:
    """Execute a Linear GraphQL query with retry on transient errors."""
    resp = client.post(
        _LINEAR_API,
        json={"query": query, "variables": variables or {}},
    )
    resp.raise_for_status()
    data = resp.json()
    if "errors" in data:
        raise ValueError(f"GraphQL errors: {data['errors']}")
    return data["data"]


# ---------------------------------------------------------------------------
# Issue data extraction
# ---------------------------------------------------------------------------


def _extract_issue_content(issue: dict[str, Any]) -> str:
    """Build enriched content from a Linear issue: title + description + comments.

    Truncated to _MAX_CONTENT_CHARS for the embedding model context window.
    """
    parts: list[str] = []

    title = issue.get("title", "")
    if title:
        parts.append(title)

    description = issue.get("description", "") or ""
    if description:
        parts.append(description)

    comments = issue.get("comments", {})
    if isinstance(comments, dict):
        for node in comments.get("nodes", []):
            body = node.get("body", "") or ""
            if body.strip():
                parts.append(body)

    content = "\n\n".join(parts)
    if len(content) > _MAX_CONTENT_CHARS:
        content = content[:_MAX_CONTENT_CHARS]
    return content


# ---------------------------------------------------------------------------
# Tier 1: Explicit link detection
# ---------------------------------------------------------------------------


def _try_attachments_lookup(
    client: httpx.Client,
    repo_url: str,
    pr_number: int,
) -> dict[str, Any] | None:
    """Tier 1a: Query Linear attachments for issues linked to this PR URL."""
    pr_url = f"{repo_url}/pull/{pr_number}"
    try:
        data = _linear_query(client, _ATTACHMENTS_QUERY, {"url": pr_url})
        nodes = data.get("attachments", {}).get("nodes", [])
        for node in nodes:
            issue = node.get("issue")
            if issue and issue.get("identifier"):
                return issue
    except Exception:
        logger.debug("Attachments lookup failed for PR #%d", pr_number)
    return None


def _try_pr_body_scan(pr_body: str, pr_comments: list[str]) -> str | None:
    """Tier 1b: Scan PR body + comments for Linear issue URLs or identifiers.

    Returns the first Linear issue identifier found, or None.
    """
    texts = [pr_body, *pr_comments]

    for text in texts:
        if not text:
            continue
        # Check for Linear URLs first (most reliable)
        url_match = _LINEAR_URL_RE.search(text)
        if url_match:
            return url_match.group(1)

    # Fallback: check for standalone issue IDs (e.g. ENG-123)
    for text in texts:
        if not text:
            continue
        id_match = _LINEAR_ID_RE.search(text)
        if id_match:
            return id_match.group(1)

    return None


def _try_branch_name_extract(branch_name: str) -> str | None:
    """Tier 1c: Extract issue ID from branch name (strict: must be at START).

    e.g. ``ENG-123-feature-name`` -> ``ENG-123``
    """
    if not branch_name:
        return None
    match = _BRANCH_ISSUE_RE.match(branch_name)
    return match.group(1) if match else None


def _fetch_issue_by_identifier(
    client: httpx.Client,
    identifier: str,
) -> dict[str, Any] | None:
    """Fetch a full Linear issue by its identifier (e.g. ENG-123)."""
    try:
        data = _linear_query(client, _ISSUE_BY_IDENTIFIER_QUERY, {"identifier": identifier})
        nodes = data.get("issues", {}).get("nodes", [])
        return nodes[0] if nodes else None
    except Exception:
        logger.debug("Failed to fetch issue by identifier: %s", identifier)
        return None


# ---------------------------------------------------------------------------
# Tier 2: Semantic search
# ---------------------------------------------------------------------------


def _semantic_search_linear(
    client: httpx.Client,
    query_text: str,
) -> dict[str, Any] | None:
    """Tier 2: Search Linear issues by PR title + description snippet."""
    if not query_text.strip():
        return None
    try:
        data = _linear_query(client, _ISSUE_SEARCH_QUERY, {"query": query_text[:500], "first": 3})
        nodes = data.get("issueSearch", {}).get("nodes", [])
        return nodes[0] if nodes else None
    except Exception:
        logger.debug("Semantic search failed for query: %s...", query_text[:60])
        return None


# ---------------------------------------------------------------------------
# Three-tier pipeline
# ---------------------------------------------------------------------------


def _find_linear_issue_for_pr(
    client: httpx.Client,
    repo_url: str,
    pr_number: int,
    pr_body: str,
    pr_comments: list[str],
    branch_name: str,
    pr_title: str,
) -> tuple[dict[str, Any] | None, str]:
    """Run the 3-tier linking pipeline for a single PR.

    Returns:
        (issue_dict_or_none, match_confidence) where confidence is
        "high", "medium", or "none".
    """
    # Tier 1a: Attachments reverse lookup
    issue = _try_attachments_lookup(client, repo_url, pr_number)
    if issue:
        return issue, "high"

    # Tier 1b: PR body/comment scan
    identifier = _try_pr_body_scan(pr_body, pr_comments)
    if identifier:
        issue = _fetch_issue_by_identifier(client, identifier)
        if issue:
            return issue, "high"

    # Tier 1c: Branch name extraction
    identifier = _try_branch_name_extract(branch_name)
    if identifier:
        issue = _fetch_issue_by_identifier(client, identifier)
        if issue:
            return issue, "high"

    # Tier 2: Semantic search
    search_query = pr_title
    if pr_body:
        search_query += " " + pr_body[:200]
    issue = _semantic_search_linear(client, search_query)
    if issue:
        return issue, "medium"

    # Tier 3: No match
    return None, "none"


# ---------------------------------------------------------------------------
# PR detail fetching (branch name + comments)
# ---------------------------------------------------------------------------


def _fetch_pr_branch_name(repo_path: Path, pr_number: int) -> str:
    """Fetch the branch name for a PR via ``gh pr view``."""
    cmd = [
        "gh",
        "pr",
        "view",
        str(pr_number),
        "--json",
        "headRefName",
    ]
    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(result.stdout)
        return data.get("headRefName", "")
    except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError):
        return ""


def _fetch_pr_details_for_enrichment(
    repo_path: Path,
    pr_number: int,
) -> dict[str, Any] | None:
    """Fetch PR body, comments, title, and merge commit SHA via ``gh pr view``."""
    cmd = [
        "gh",
        "pr",
        "view",
        str(pr_number),
        "--json",
        "body,comments,title,mergeCommit,headRefName",
    ]
    try:
        result = subprocess.run(
            cmd,
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(result.stdout)
    except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError) as exc:
        logger.warning("Failed to fetch PR #%d for enrichment: %s", pr_number, exc)
        return None


def _get_repo_url(repo_path: Path) -> str:
    """Get the GitHub repository URL from ``gh repo view``."""
    try:
        result = subprocess.run(
            ["gh", "repo", "view", "--json", "url"],
            cwd=repo_path,
            capture_output=True,
            text=True,
            check=True,
        )
        data = json.loads(result.stdout)
        return data.get("url", "")
    except (subprocess.CalledProcessError, FileNotFoundError, json.JSONDecodeError):
        return ""


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def enrich_with_linear_issues(
    repo_path: Path,
    store: IntentStore,
    linear_api_key: str,
    *,
    full_enrichment: bool = False,
    output_dir: Path | None = None,
    max_prs: int = 200,
) -> EnrichmentResult:
    """Extract Linear issues linked to PRs and upsert to Pinecone.

    Pipeline:
    1. Load enrichment state (skip already-processed PRs unless full_enrichment)
    2. Build PR mapping via existing pr_enricher._build_pr_mapping
    3. For each PR, run 3-tier linking to find Linear issues
    4. Create IntentRecords for matched issues
    5. Batch upsert to Pinecone
    6. Save enrichment state

    Args:
        repo_path: Absolute path to the repository root.
        store: IntentStore for Pinecone upsert.
        linear_api_key: Linear personal API key.
        full_enrichment: If True, reprocess all PRs ignoring state.
        output_dir: Directory for state file. Defaults to repo_path / ".code-intel".
        max_prs: Maximum number of merged PRs to process.

    Returns:
        EnrichmentResult with counts.

    Raises:
        ValueError: If linear_api_key is empty.
    """
    if not linear_api_key:
        raise ValueError("Linear API key is required for enrichment")

    if output_dir is None:
        output_dir = repo_path / ".code-intel"
    output_dir.mkdir(parents=True, exist_ok=True)

    # Load incremental state
    state = EnrichmentState.load(output_dir)

    # Build PR mapping: commit_sha -> pr_number
    mapping = _build_pr_mapping(repo_path, max_prs)
    if not mapping:
        logger.info("No PR mapping found; skipping Linear enrichment")
        return EnrichmentResult(0, 0, 0, 0, 0)

    # Deduplicate: unique PR numbers
    pr_numbers = sorted(set(mapping.values()))

    # Filter already-processed PRs (incremental mode)
    if not full_enrichment and state.last_pr_number > 0:
        pr_numbers = [n for n in pr_numbers if n > state.last_pr_number]
        if not pr_numbers:
            logger.info("All PRs already processed (last: #%d)", state.last_pr_number)
            return EnrichmentResult(0, 0, 0, 0, 0)

    logger.info("Processing %d PRs for Linear enrichment", len(pr_numbers))

    # Get repo URL for attachment lookups
    repo_url = _get_repo_url(repo_path)

    # Build reverse mapping: pr_number -> merge commit SHA
    pr_to_sha: dict[int, str] = {}
    for sha, pr_num in mapping.items():
        if pr_num not in pr_to_sha:
            pr_to_sha[pr_num] = sha

    records: list[IntentRecord] = []
    high = 0
    medium = 0
    no_match = 0
    errors = 0

    with httpx.Client(
        headers={"Authorization": linear_api_key},
        timeout=30.0,
    ) as client:
        for pr_number in pr_numbers:
            try:
                pr_details = _fetch_pr_details_for_enrichment(repo_path, pr_number)
                if pr_details is None:
                    errors += 1
                    continue

                pr_title = str(pr_details.get("title", ""))
                pr_body = str(pr_details.get("body", "") or "")
                branch_name = str(pr_details.get("headRefName", ""))

                # Extract comment bodies
                pr_comments: list[str] = []
                comments_data = pr_details.get("comments", [])
                if isinstance(comments_data, list):
                    for c in comments_data:
                        if isinstance(c, dict):
                            body = c.get("body", "")
                            if body:
                                pr_comments.append(str(body))

                merge_commit = pr_details.get("mergeCommit", {})
                merge_sha = ""
                if isinstance(merge_commit, dict):
                    merge_sha = merge_commit.get("oid", "")
                if not merge_sha:
                    merge_sha = pr_to_sha.get(pr_number, "")

                # Run 3-tier linking
                issue, confidence = _find_linear_issue_for_pr(
                    client=client,
                    repo_url=repo_url,
                    pr_number=pr_number,
                    pr_body=pr_body,
                    pr_comments=pr_comments,
                    branch_name=branch_name,
                    pr_title=pr_title,
                )

                if issue is not None and confidence in ("high", "medium"):
                    identifier = issue.get("identifier", "")
                    content = _extract_issue_content(issue)
                    raw_text = f"{issue.get('title', '')} {issue.get('description', '') or ''}"
                    if len(raw_text) > _MAX_RAW_TEXT_CHARS:
                        raw_text = raw_text[:_MAX_RAW_TEXT_CHARS]

                    record = IntentRecord(
                        _id=f"linear:{identifier}",
                        content=content,
                        source_type=SOURCE_TYPE_LINEAR,
                        commit_sha=merge_sha,
                        pr_number=pr_number,
                        author="",
                        date="",
                        file_paths=[],
                        symbol_ids=[],
                        annotation_type="",
                        raw_text=raw_text,
                        match_confidence=confidence,
                        linear_issue_id=identifier,
                    )
                    records.append(record)

                    # Update enrichment links for cross-reference backfill
                    state.enrichment_links[str(pr_number)] = {
                        "linear_issue_id": identifier,
                    }

                    if confidence == "high":
                        high += 1
                    else:
                        medium += 1
                else:
                    no_match += 1
                    logger.debug("No Linear issue found for PR #%d: %s", pr_number, pr_title)

            except Exception:
                logger.warning("Error processing PR #%d for Linear enrichment", pr_number, exc_info=True)
                errors += 1

    # Batch upsert
    upserted = 0
    if records:
        upserted = store.upsert_batch(records)
        logger.info("Upserted %d Linear issue records", upserted)

    # Update and save state
    if pr_numbers:
        state.last_pr_number = max(pr_numbers)
    state.save(output_dir)

    return EnrichmentResult(
        records_upserted=upserted,
        high_confidence=high,
        medium_confidence=medium,
        no_match=no_match,
        errors=errors,
    )
