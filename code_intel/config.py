"""Centralized configuration with environment variable overrides.

All configurable constants are defined here with sensible defaults. Users can
override any value via environment variables prefixed with ``CODE_INTEL_``.

Usage::

    from code_intel.config import SYNTHESIS_MODEL, TOKEN_BUDGET

Environment variables:
    CODE_INTEL_MODEL             LLM model for feature synthesis (default: claude-sonnet-4-6)
    CODE_INTEL_TOKEN_BUDGET      Max context tokens for synthesis (default: 100000)
    CODE_INTEL_PINECONE_INDEX    Pinecone index name (default: code-intel)
    CODE_INTEL_EMBEDDING_MODEL   GCP embedding model (default: gemini-embedding-001)
    CODE_INTEL_EMBEDDING_DIM     Embedding vector dimension (default: 768)
    CODE_INTEL_RERANKER_MODEL    Pinecone reranker model (default: bge-reranker-v2-m3)
"""

from __future__ import annotations

import os

# ---------------------------------------------------------------------------
# LLM synthesis
# ---------------------------------------------------------------------------

SYNTHESIS_MODEL: str = os.getenv("CODE_INTEL_MODEL", "claude-sonnet-4-6")
"""Claude model used for feature documentation synthesis."""

TOKEN_BUDGET: int = int(os.getenv("CODE_INTEL_TOKEN_BUDGET", "100000"))
"""Maximum token budget for synthesis context assembly."""

# ---------------------------------------------------------------------------
# Pinecone vector store
# ---------------------------------------------------------------------------

PINECONE_INDEX: str = os.getenv("CODE_INTEL_PINECONE_INDEX", "code-intel")
"""Pinecone index name for intent and feature vectors."""

RERANKER_MODEL: str = os.getenv("CODE_INTEL_RERANKER_MODEL", "bge-reranker-v2-m3")
"""Pinecone reranker model for search result reranking."""

INTENT_EMBEDDING_MODEL: str = "llama-text-embed-v2"
"""Server-side embedding model used by Pinecone for intent/feature records."""

# ---------------------------------------------------------------------------
# GCP embeddings (optional)
# ---------------------------------------------------------------------------

GCP_EMBEDDING_MODEL: str = os.getenv("CODE_INTEL_EMBEDDING_MODEL", "gemini-embedding-001")
"""Google Gemini model for semantic embeddings."""

GCP_EMBEDDING_DIM: int = int(os.getenv("CODE_INTEL_EMBEDDING_DIM", "768"))
"""Embedding vector dimension for the GCP embedding model."""
