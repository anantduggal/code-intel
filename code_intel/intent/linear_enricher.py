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
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import backoff
import httpx

from code_intel.intent.models import SOURCE_TYPE_LINEAR, EnrichmentResult, EnrichmentState, IntentRecord
from code_intel.intent.pull_requests import pr_numbers_by_merge_commit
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

    return "\n\n".join(parts)[:_MAX_CONTENT_CHARS]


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
    except Exception:  # noqa: BLE001 - best effort: the next lookup strategy runs
        logger.debug("Attachments lookup failed for PR #%d", pr_number, exc_info=True)
    return None


def _try_pr_body_scan(pr_body: str, pr_comments: Sequence[str]) -> str | None:
    """Tier 1b: Scan PR body + comments for Linear issue URLs or identifiers.

    Returns the first Linear issue identifier found, or None. A Linear URL in any text wins over a bare identifier
    (e.g. ENG-123) in an earlier one, because a bare match may name no issue at all (UTF-8 fits the pattern too).
    """
    texts = [text for text in (pr_body, *pr_comments) if text]
    for pattern in (_LINEAR_URL_RE, _LINEAR_ID_RE):
        for text in texts:
            match = pattern.search(text)
            if match:
                return match.group(1)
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
    except Exception:  # noqa: BLE001 - best effort: the next lookup strategy runs
        logger.debug("Failed to fetch issue by identifier: %s", identifier, exc_info=True)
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
    except Exception:  # noqa: BLE001 - best effort: the next lookup strategy runs
        logger.debug("Semantic search failed for query: %s...", query_text[:60], exc_info=True)
        return None


# ---------------------------------------------------------------------------
# PR details from gh
# ---------------------------------------------------------------------------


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


@dataclass(frozen=True)
class _PullRequest:
    """One merged PR as the linking reads it: the texts that can name its issue, and the commit its record names."""

    number: int
    title: str
    body: str
    branch: str
    comments: tuple[str, ...]
    merge_sha: str


def _read_pull_request(number: int, details: dict[str, Any], fallback_sha: str) -> _PullRequest:
    """Read ``gh pr view`` JSON leniently: a missing field, a null body or comments that are not a list read as empty.

    ``fallback_sha`` (a commit the PR mapping gave this PR) stands in when the PR has no merge commit, so a record
    still points at code.
    """
    comments = details.get("comments", [])
    merge_commit = details.get("mergeCommit", {})
    merge_sha = merge_commit.get("oid", "") if isinstance(merge_commit, dict) else ""
    return _PullRequest(
        number=number,
        title=str(details.get("title", "")),
        body=str(details.get("body", "") or ""),
        branch=str(details.get("headRefName", "")),
        comments=_comment_bodies(comments),
        merge_sha=merge_sha or fallback_sha,
    )


def _comment_bodies(comments: object) -> tuple[str, ...]:
    """The non-empty comment bodies in ``gh pr view --json comments`` output."""
    if not isinstance(comments, list):
        return ()
    bodies = (comment.get("body", "") for comment in comments if isinstance(comment, dict))
    return tuple(str(body) for body in bodies if body)


# ---------------------------------------------------------------------------
# Three-tier pipeline
# ---------------------------------------------------------------------------


def _find_linear_issue_for_pr(
    client: httpx.Client,
    repo_url: str,
    pr: _PullRequest,
) -> tuple[dict[str, Any] | None, Literal["high", "medium", "none"]]:
    """Run the 3-tier linking pipeline for a single PR.

    Returns:
        (issue_dict_or_none, match_confidence) where confidence is
        "high", "medium", or "none".
    """
    # Tier 1a: Attachments reverse lookup
    issue = _try_attachments_lookup(client, repo_url, pr.number)
    if issue:
        return issue, "high"

    # Tier 1b: PR body/comment scan
    identifier = _try_pr_body_scan(pr.body, pr.comments)
    if identifier:
        issue = _fetch_issue_by_identifier(client, identifier)
        if issue:
            return issue, "high"

    # Tier 1c: Branch name extraction
    identifier = _try_branch_name_extract(pr.branch)
    if identifier:
        issue = _fetch_issue_by_identifier(client, identifier)
        if issue:
            return issue, "high"

    # Tier 2: Semantic search
    search_query = pr.title
    if pr.body:
        search_query += " " + pr.body[:200]
    issue = _semantic_search_linear(client, search_query)
    if issue:
        return issue, "medium"

    # Tier 3: No match
    return None, "none"


def _issue_record(issue: dict[str, Any], confidence: str, pr: _PullRequest) -> IntentRecord:
    """The intent record for a Linear issue matched to a merged PR."""
    identifier = issue.get("identifier", "")
    content = _extract_issue_content(issue)
    raw_text = f"{issue.get('title', '')} {issue.get('description', '') or ''}"
    return IntentRecord(
        _id=f"linear:{identifier}",
        content=content,
        source_type=SOURCE_TYPE_LINEAR,
        commit_sha=pr.merge_sha,
        pr_number=pr.number,
        author="",
        date="",
        file_paths=[],
        symbol_ids=[],
        annotation_type="",
        raw_text=raw_text[:_MAX_RAW_TEXT_CHARS],
        match_confidence=confidence,
        linear_issue_id=identifier,
    )


# ---------------------------------------------------------------------------
# Choosing the PRs, and linking one
# ---------------------------------------------------------------------------

# What became of one PR; each outcome is one of EnrichmentResult's counts.
_Outcome = Literal["high", "medium", "none", "error"]


def _prs_to_enrich(mapping: dict[str, int], state: EnrichmentState, *, full_enrichment: bool) -> list[int]:
    """The PR numbers to process, ascending: all of them, or in incremental mode only those after the last run's."""
    pr_numbers = sorted(set(mapping.values()))
    if not full_enrichment and state.last_pr_number > 0:
        return [n for n in pr_numbers if n > state.last_pr_number]
    return pr_numbers


def _first_commit_of_each_pr(mapping: dict[str, int]) -> dict[int, str]:
    """PR number -> the first commit the mapping gives it, which a record names when its PR has no merge commit."""
    first: dict[int, str] = {}
    for sha, pr_number in mapping.items():
        first.setdefault(pr_number, sha)
    return first


def _link_pr(
    client: httpx.Client,
    repo_path: Path,
    repo_url: str,
    pr_number: int,
    fallback_sha: str,
) -> tuple[_Outcome, IntentRecord | None]:
    """Find the Linear issue behind one merged PR: the outcome and, on a match, the record to upsert.

    ``gh`` giving no details is the "error" outcome; any other failure raises, for the caller to count.
    """
    details = _fetch_pr_details_for_enrichment(repo_path, pr_number)
    if details is None:
        return "error", None
    pr = _read_pull_request(pr_number, details, fallback_sha)
    issue, confidence = _find_linear_issue_for_pr(client, repo_url, pr)
    if issue is None:
        logger.debug("No Linear issue found for PR #%d: %s", pr_number, pr.title)
        return "none", None
    return confidence, _issue_record(issue, confidence, pr)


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
    2. Build PR mapping via pull_requests.pr_numbers_by_merge_commit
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

    state = EnrichmentState.load(output_dir)
    mapping = pr_numbers_by_merge_commit(repo_path, max_prs)  # commit sha -> PR number
    if not mapping:
        logger.info("No PR mapping found; skipping Linear enrichment")
        return EnrichmentResult(0, 0, 0, 0, 0)

    pr_numbers = _prs_to_enrich(mapping, state, full_enrichment=full_enrichment)
    if not pr_numbers:  # only an incremental run can come up empty: the mapping names at least one PR
        logger.info("All PRs already processed (last: #%d)", state.last_pr_number)
        return EnrichmentResult(0, 0, 0, 0, 0)

    logger.info("Processing %d PRs for Linear enrichment", len(pr_numbers))
    repo_url = _get_repo_url(repo_path)  # attachments name the PR by its URL
    pr_to_sha = _first_commit_of_each_pr(mapping)

    records: list[IntentRecord] = []
    outcomes: Counter[_Outcome] = Counter()
    with httpx.Client(headers={"Authorization": linear_api_key}, timeout=30.0) as client:
        for pr_number in pr_numbers:
            # The guard covers all of one PR, its saved link included, so a malformed state file costs one PR too.
            try:
                outcome, record = _link_pr(client, repo_path, repo_url, pr_number, pr_to_sha.get(pr_number, ""))
                if record is not None:
                    records.append(record)
                    # Read back by the cross-reference backfill on commit and PR records.
                    state.enrichment_links[str(pr_number)] = {"linear_issue_id": record.linear_issue_id}
            except Exception:  # noqa: BLE001 - one PR must not stop the batch; it counts as an error
                logger.warning("Error processing PR #%d for Linear enrichment", pr_number, exc_info=True)
                outcome = "error"
            outcomes[outcome] += 1

    upserted = 0
    if records:
        upserted = store.upsert_batch(records)
        logger.info("Upserted %d Linear issue records", upserted)

    state.last_pr_number = max(pr_numbers)
    state.save(output_dir)
    return EnrichmentResult(
        records_upserted=upserted,
        high_confidence=outcomes["high"],
        medium_confidence=outcomes["medium"],
        no_match=outcomes["none"],
        errors=outcomes["error"],
    )
