"""Intent record model and constants for Pinecone vector storage."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

from code_intel.config import (
    INTENT_EMBEDDING_MODEL,
    PINECONE_INDEX,
    RERANKER_MODEL,
)

# ---------------------------------------------------------------------------
# Pinecone configuration
# ---------------------------------------------------------------------------

PINECONE_NAMESPACE = "intent"
BATCH_SIZE = 96
EMBEDDING_MODEL = INTENT_EMBEDDING_MODEL

# ---------------------------------------------------------------------------
# Metadata size limits (Pinecone: 40KB flat JSON per record)
# ---------------------------------------------------------------------------

MAX_SYMBOL_IDS = 50
MAX_FILE_PATHS = 100
MAX_RAW_TEXT_BYTES = 2048

# ---------------------------------------------------------------------------
# Trivial commit patterns — matched case-insensitively against full message
# ---------------------------------------------------------------------------

TRIVIAL_COMMIT_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"^\s*fix\s*typo", re.IGNORECASE),
    re.compile(r"^\s*wip\b", re.IGNORECASE),
    re.compile(r"^\s*merge\s+(main|master|develop)", re.IGNORECASE),
    re.compile(r"^\s*bump\s+version", re.IGNORECASE),
    re.compile(r"^\s*formatting\s*$", re.IGNORECASE),
    re.compile(r"^\s*lint\s*$", re.IGNORECASE),
]

# ---------------------------------------------------------------------------
# Source type constants for enrichment records
# ---------------------------------------------------------------------------

SOURCE_TYPE_LINEAR = "linear_issue"
SOURCE_TYPE_NOTION = "notion_doc"

# ---------------------------------------------------------------------------
# Enrichment state file
# ---------------------------------------------------------------------------

_ENRICHMENT_STATE_FILE = ".enrichment_state.json"


@dataclass
class IntentRecord:
    """A single intent record destined for Pinecone.

    The ``content`` field is embedded server-side by llama-text-embed-v2
    via Pinecone's integrated embedding. All other fields become flat
    metadata on the Pinecone record.
    """

    _id: str
    content: str
    source_type: str  # "commit" | "comment" | "pr_description" | "pr_review" | "linear_issue" | "notion_doc"
    commit_sha: str
    pr_number: int | None
    author: str
    date: str  # ISO format
    file_paths: list[str]
    symbol_ids: list[str]
    annotation_type: str  # "" | "TODO" | "FIXME" | "HACK" | "NOTE"
    raw_text: str

    # Optional enrichment fields — defaults ensure existing construction sites work unchanged
    match_confidence: str = ""  # "" (not enriched) | "high" | "medium" | "none"
    linear_issue_id: str = ""  # e.g. "ENG-123"
    notion_page_id: str = ""  # Notion page UUID

    def to_pinecone_dict(self) -> dict[str, object]:
        """Convert to a flat dict for ``index.upsert_records()``.

        Caps symbol_ids at 50, file_paths at 100, and raw_text at 2KB
        to stay within Pinecone's 40KB metadata limit.
        """
        raw_text = self.raw_text
        if len(raw_text.encode("utf-8")) > MAX_RAW_TEXT_BYTES:
            # Truncate to MAX_RAW_TEXT_BYTES (approximate via char slicing)
            raw_text = raw_text[:MAX_RAW_TEXT_BYTES]
            while len(raw_text.encode("utf-8")) > MAX_RAW_TEXT_BYTES:
                raw_text = raw_text[:-1]

        result: dict[str, object] = {
            "_id": self._id,
            "content": self.content,
            "source_type": self.source_type,
            "commit_sha": self.commit_sha,
            "author": self.author,
            "date": self.date,
            "file_paths": self.file_paths[:MAX_FILE_PATHS],
            "symbol_ids": self.symbol_ids[:MAX_SYMBOL_IDS],
            "annotation_type": self.annotation_type,
            "raw_text": raw_text,
        }

        if self.pr_number is not None:
            result["pr_number"] = self.pr_number

        # Enrichment fields — sparse metadata (only when non-empty)
        if self.match_confidence:
            result["match_confidence"] = self.match_confidence
        if self.linear_issue_id:
            result["linear_issue_id"] = self.linear_issue_id
        if self.notion_page_id:
            result["notion_page_id"] = self.notion_page_id

        return result


@dataclass
class EnrichmentResult:
    """Summary of an enrichment run."""

    records_upserted: int
    high_confidence: int
    medium_confidence: int
    no_match: int
    errors: int


@dataclass
class EnrichmentState:
    """Tracks last-processed position for incremental enrichment.

    Persisted to ``.code-intel/.enrichment_state.json`` so that subsequent
    runs skip already-processed PRs/commits.
    """

    last_pr_number: int = 0
    last_commit_sha: str = ""
    enrichment_links: dict[str, dict[str, str]] = field(default_factory=dict)
    # enrichment_links maps pr_number (str) -> {linear_issue_id, notion_page_id}
    # Used for cross-reference backfill on existing records

    @staticmethod
    def load(output_dir: Path) -> EnrichmentState:
        """Load enrichment state from disk, or return defaults if not found."""
        state_path = output_dir / _ENRICHMENT_STATE_FILE
        if state_path.exists():
            try:
                data = json.loads(state_path.read_text())
                return EnrichmentState(
                    last_pr_number=data.get("last_pr_number", 0),
                    last_commit_sha=data.get("last_commit_sha", ""),
                    enrichment_links=data.get("enrichment_links", {}),
                )
            except (json.JSONDecodeError, KeyError):
                pass
        return EnrichmentState()

    def save(self, output_dir: Path) -> None:
        """Persist enrichment state to disk."""
        state_path = output_dir / _ENRICHMENT_STATE_FILE
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps(
                {
                    "last_pr_number": self.last_pr_number,
                    "last_commit_sha": self.last_commit_sha,
                    "enrichment_links": self.enrichment_links,
                },
                indent=2,
            )
        )
