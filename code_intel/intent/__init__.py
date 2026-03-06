"""Intent capture package — git history to vector embeddings pipeline."""

from code_intel.intent.comment_extractor import extract_comments
from code_intel.intent.commit_extractor import extract_commits
from code_intel.intent.linear_enricher import enrich_with_linear_issues
from code_intel.intent.models import EnrichmentResult, IntentRecord
from code_intel.intent.notion_enricher import enrich_with_notion_docs
from code_intel.intent.pr_enricher import enrich_with_pr_data
from code_intel.intent.store import IntentStore

__all__ = [
    "EnrichmentResult",
    "IntentRecord",
    "IntentStore",
    "enrich_with_linear_issues",
    "enrich_with_notion_docs",
    "enrich_with_pr_data",
    "extract_comments",
    "extract_commits",
]
