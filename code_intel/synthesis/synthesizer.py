"""LLM-powered feature documentation synthesizer.

Calls the Anthropic Claude API with structured output to generate feature
documentation from assembled context. Includes token budget management,
context prioritization, adaptive schema selection, and retry with backoff.
"""

from __future__ import annotations

import copy
import functools
import json
import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import backoff

from code_intel.extras import require
from code_intel.synthesis.assembler import AssembledContext
from code_intel.synthesis.prompts import (
    FULL_SCHEMA,
    LARGE_THRESHOLD,
    SMALL_SCHEMA,
    SMALL_THRESHOLD,
    SYSTEM_PROMPT,
    format_context_for_llm,
    render_markdown,
)

if TYPE_CHECKING:
    import anthropic

logger = logging.getLogger(__name__)


def _anthropic() -> Any:
    """Import the Anthropic SDK (optional 'synthesis' extra)."""
    return require("synthesis", "anthropic")


# Default model for synthesis.
DEFAULT_MODEL = "claude-sonnet-4-6"

# Token budget threshold -- if input exceeds this, context is prioritized.
TOKEN_BUDGET = 100_000

# Refinement prompt for large features (draft-then-refine).
_REFINE_PROMPT = """\
You previously generated a draft feature document. Please refine it:

1. Ensure the architecture section fully describes the data flow between components.
2. Verify all key files from the code context are represented in the key_files section.
3. Strengthen design_decisions with concrete tradeoffs where possible.
4. Keep the same JSON schema.

Previous draft:
{draft_json}

Original context:
{context_text}
"""


@dataclass
class SynthesisResult:
    """Output of a synthesis run."""

    feature_name: str
    markdown: str
    schema_used: str
    input_tokens: int
    output_tokens: int
    model: str
    was_refined: bool


def synthesize_feature(
    ctx: AssembledContext,
    model: str = DEFAULT_MODEL,
    client: anthropic.Anthropic | None = None,
) -> SynthesisResult:
    """Synthesize feature documentation from assembled context.

    Orchestrates schema selection, token counting, budget management,
    Claude API call, optional refinement for large features, and markdown
    rendering.

    Args:
        ctx: Assembled context from the assembler.
        model: Claude model name to use.
        client: Optional Anthropic client (created from env var if None).

    Returns:
        SynthesisResult with markdown output and metadata.
    """
    if client is None:
        client = _anthropic().Anthropic()

    # Classify feature size and select schema
    symbol_count = len(ctx.changed_symbols)
    if symbol_count <= SMALL_THRESHOLD:
        schema = SMALL_SCHEMA
        schema_name = "small"
    else:
        schema = FULL_SCHEMA
        schema_name = "full"

    is_large = symbol_count > LARGE_THRESHOLD

    # Format context for LLM
    context_text = format_context_for_llm(ctx)

    # Estimate tokens (~4 chars per token) and prioritize if over budget
    estimated_tokens = len(context_text) // 4
    input_tokens = estimated_tokens

    if estimated_tokens > TOKEN_BUDGET:
        ctx = _prioritize_context(ctx, TOKEN_BUDGET)
        context_text = format_context_for_llm(ctx)
        estimated_tokens = len(context_text) // 4
        input_tokens = estimated_tokens

    if estimated_tokens > TOKEN_BUDGET:
        ctx = _prioritize_context(ctx, TOKEN_BUDGET // 2)
        context_text = format_context_for_llm(ctx)
        input_tokens = len(context_text) // 4

    # Single API call — the actual synthesis
    result_dict = _call_claude(client, model, SYSTEM_PROMPT, context_text, schema)
    output_tokens = 0
    was_refined = False

    # Render to markdown
    markdown = render_markdown(result_dict, ctx)
    feature_name = result_dict.get("feature_name", "Untitled Feature")

    return SynthesisResult(
        feature_name=feature_name,
        markdown=markdown,
        schema_used=schema_name,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        model=model,
        was_refined=was_refined,
    )


@functools.cache
def _with_retry(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Wrap *fn* with exponential backoff on the SDK's transient errors.

    Built on first use so the SDK is imported only when synthesis actually runs.
    """
    sdk = _anthropic()
    return backoff.on_exception(
        backoff.expo,
        (sdk.RateLimitError, sdk.APIConnectionError, sdk.InternalServerError),
        max_tries=3,
        jitter=backoff.full_jitter,
    )(fn)


def _call_claude(
    client: anthropic.Anthropic,
    model: str,
    system: str,
    content: str,
    schema: dict[str, Any],
) -> dict[str, Any]:
    """Call Claude API with structured output, retrying transient errors (see :func:`_call_claude_once`)."""
    return _with_retry(_call_claude_once)(client, model, system, content, schema)


def _call_claude_once(
    client: anthropic.Anthropic,
    model: str,
    system: str,
    content: str,
    schema: dict[str, Any],
) -> dict[str, Any]:
    """Call Claude API with structured output and retry.

    Uses output_config.format for guaranteed JSON schema compliance.

    Args:
        client: Anthropic client instance.
        model: Model name.
        system: System prompt.
        content: User message content.
        schema: JSON Schema dict for structured output.

    Returns:
        Parsed JSON dict from Claude's response.
    """
    response = client.messages.create(
        model=model,
        max_tokens=16000,
        system=system,
        messages=[{"role": "user", "content": content}],
        output_config={"format": {"type": "json_schema", "schema": schema}},
    )

    text = response.content[0].text
    if response.stop_reason == "max_tokens":
        logger.warning("Response truncated (hit max_tokens), attempting to parse partial JSON")
    return json.loads(text)


def _prioritize_context(ctx: AssembledContext, budget: int) -> AssembledContext:
    """Create a prioritized copy of the context for token budget management.

    Priority order (keep first, drop last):
    1. Entry point source bodies
    2. Commit messages + PR description
    3. Key function source bodies
    4. Blast radius
    5. Helper metadata
    6. PR comments
    7. Intent results

    Each level is progressively stripped if tokens remain over budget.
    """
    result = copy.copy(ctx)

    # Level 1: Drop intent results
    result = copy.copy(result)
    result.intent_results = []

    # Level 2: Drop PR comments
    result.pr_comments = []

    # Level 3: Drop helper metadata
    result.helper_metadata = []

    # Level 4: Truncate key function sources to signature + docstring only
    truncated_fns: list[dict[str, Any]] = []
    for kf in result.key_functions:
        truncated = {**kf}
        # Keep only the first line (def/class signature) and docstring
        source = kf.get("source", "")
        if source:
            lines = source.split("\n")
            # Keep signature line(s) and docstring
            sig_lines: list[str] = []
            for line in lines:
                sig_lines.append(line)
                if line.strip().endswith(":") and not line.strip().startswith("#"):
                    break
            truncated["source"] = "\n".join(sig_lines)
            if kf.get("docstring"):
                truncated["source"] += f'\n    """{kf["docstring"]}"""'
        truncated_fns.append(truncated)
    result.key_functions = truncated_fns

    # Level 5: Drop blast radius detail
    result.blast_radius = []

    return result


def synthesize_parallel(
    chunks: list[AssembledContext],
    model: str = DEFAULT_MODEL,
    max_concurrent: int = 12,
) -> list[tuple[AssembledContext, SynthesisResult]]:
    """Synthesize multiple context chunks in parallel via ThreadPoolExecutor.

    Shares a single Anthropic client across workers. Failed chunks are
    logged and skipped (partial failure mode).

    Args:
        chunks: List of AssembledContext chunks from split_context_by_directory.
        model: Claude model name to use.
        max_concurrent: Maximum parallel API calls (default 3).

    Returns:
        Ordered list of (context, result) tuples for successful chunks.
    """
    import time

    client = _anthropic().Anthropic()
    results: list[tuple[AssembledContext, SynthesisResult]] = []
    completed = 0
    failed = 0
    total = len(chunks)
    start_time = time.time()

    def _synth(chunk: AssembledContext) -> tuple[AssembledContext, SynthesisResult]:
        return chunk, synthesize_feature(chunk, model, client)

    with ThreadPoolExecutor(max_workers=max_concurrent) as pool:
        futures = [pool.submit(_synth, c) for c in chunks]
        for i, future in enumerate(futures):
            try:
                result = future.result()
                results.append(result)
                completed += 1
                elapsed = time.time() - start_time
                print(
                    f"  [{elapsed:5.1f}s] Chunk {completed + failed}/{total} done: {chunks[i].scope_description} ({len(chunks[i].changed_symbols)} symbols)"
                )
            except Exception:
                failed += 1
                elapsed = time.time() - start_time
                print(f"  [{elapsed:5.1f}s] Chunk {completed + failed}/{total} FAILED: {chunks[i].scope_description}")
                logger.error(
                    "Synthesis failed for chunk [%s]",
                    chunks[i].scope_description,
                    exc_info=True,
                )

    elapsed = time.time() - start_time
    print(f"  [{elapsed:5.1f}s] Parallel synthesis complete: {completed} succeeded, {failed} failed")
    return results
