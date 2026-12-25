"""Synthesize-feature MCP tool for the code-intelligence server.

Thin wrapper that registers a ``synthesize_feature`` MCP tool, allowing
programmatic synthesis of feature documentation from assembled context.
Uses ``write_feature_doc`` for atomic markdown + JSON index + Pinecone storage.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from mcp.server.fastmcp import FastMCP

from code_intel.agent.setup import leads_out
from code_intel.db import GraphStore
from code_intel.for_others import for_others
from code_intel.synthesis.assembler import assemble_context
from code_intel.synthesis.index import FEATURES_DIR, FeatureIndex
from code_intel.synthesis.store import FeatureStore, write_feature_doc
from code_intel.synthesis.synthesizer import DEFAULT_MODEL, synthesize_feature
from pipeline.fingerprint import resolve_repo_root

logger = logging.getLogger(__name__)


def register_synthesize_tool(mcp: FastMCP, adapter: GraphStore) -> None:
    """Register the synthesize_feature tool on the given MCP server.

    Args:
        mcp: The FastMCP server instance.
        adapter: The stored graph.
    """

    @mcp.tool()
    async def synthesize_feature_tool(scope: str, model: str = DEFAULT_MODEL) -> str:
        """Synthesize feature documentation from a PR number, commit range, or 'recent'.

        Assembles multi-source context (structural graph, intent records, code)
        and calls Claude to produce structured feature documentation.

        Args:
            scope: PR number (e.g. "42"), commit range (e.g. "abc..def"), or "recent".
            model: Claude model name (default: claude-sonnet-4-5-20250514).
        """
        if not os.getenv("ANTHROPIC_API_KEY"):
            return "Error: ANTHROPIC_API_KEY not set. Set this environment variable to use synthesis."

        if away := leads_out(Path.cwd(), FEATURES_DIR):
            return f"Error: {FEATURES_DIR} is a link that leads out of the repository, to {away}. Remove it, or put a folder there."

        # Create IntentStore if Pinecone key available
        intent_store = None
        if os.getenv("PINECONE_API_KEY"):
            try:
                from code_intel.intent.store import IntentStore

                intent_store = IntentStore()
            except Exception as exc:  # noqa: BLE001 - optional store: synthesis runs without it
                logger.warning("IntentStore init failed (%s), continuing without intent data", exc)

        repo_path = Path.cwd()

        try:
            with for_others(resolve_repo_root(adapter.path), adapter.path, "the model is asked") as handed, handed.graph(adapter) as own:
                ctx = assemble_context(own, intent_store, repo_path, scope)
        except Exception:
            logger.exception("Context assembly failed")
            return f"Error: Failed to assemble context for scope '{scope}'. Check git repository and scope format."

        try:
            result = synthesize_feature(ctx, model)
        except Exception:
            logger.exception("Synthesis failed")
            return "Error: Synthesis failed. Check ANTHROPIC_API_KEY and model availability."

        # Write output via storage pipeline
        output_dir = Path(FEATURES_DIR)
        index = FeatureIndex(output_dir)

        feature_store: FeatureStore | None = None
        if os.getenv("PINECONE_API_KEY"):
            try:
                feature_store = FeatureStore()
            except Exception as exc:  # noqa: BLE001 - optional store: the doc is still written locally
                logger.warning("FeatureStore init failed (%s), continuing without Pinecone", exc)

        try:
            output_path = write_feature_doc(result, ctx, output_dir, index, feature_store)
        except Exception:
            logger.exception("Storage pipeline failed")
            return "Error: Synthesis succeeded but storage pipeline failed. Check file permissions."

        return (
            f"## Synthesis Complete\n\n"
            f"**Feature:** {result.feature_name}\n"
            f"**Schema:** {result.schema_used}\n"
            f"**Tokens:** {result.input_tokens} input, {result.output_tokens} output\n"
            f"**Model:** {result.model}\n"
            f"**Refined:** {result.was_refined}\n"
            f"**Output:** {output_path}\n\n"
            f"{result.markdown}"
        )
