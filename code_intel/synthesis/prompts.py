"""Prompt templates and JSON schemas for feature documentation synthesis.

Contains the system prompt for Claude, adaptive JSON schemas (SMALL_SCHEMA and
FULL_SCHEMA), context formatting for LLM consumption, and markdown rendering
for synthesis output.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from code_intel.synthesis.assembler import AssembledContext

# ---------------------------------------------------------------------------
# Feature size classification thresholds
# ---------------------------------------------------------------------------

SMALL_THRESHOLD = 5  # symbols: <= this -> small schema
LARGE_THRESHOLD = 25  # symbols: > this -> large (draft + refine)

# ---------------------------------------------------------------------------
# System prompt
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """\
You are a technical documentation synthesizer for a production codebase. Your job \
is to produce structured feature documentation from assembled code context.

Your output is optimized for AI/LLM consumption -- structured, factual, and \
keyword-rich so that agents can use it as context when working on the codebase.

Guidelines:
- Be technical and precise. Use the exact names of functions, classes, files, and modules.
- Focus on WHAT the code does, HOW it is structured, and WHY design decisions were made.
- Include concrete file paths and function names -- agents need these to navigate the codebase.
- Scale output length with feature size: ~500 words for small changes, ~1500 for medium, ~3000 for large.
- For architecture descriptions, explain the data flow and component interactions.
- For design decisions, explain the tradeoff and why this approach was chosen.
- For limitations, be honest about known constraints, missing features, or technical debt.
- For dependencies, list both internal modules and external packages.
- For integration points, describe how other parts of the system interact with this feature.
- Always ground your analysis in the actual code and intent signals provided. Do not hallucinate details.
"""

# ---------------------------------------------------------------------------
# JSON Schemas for structured output
# ---------------------------------------------------------------------------

_KEY_FILE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "path": {"type": "string"},
        "functions": {"type": "array", "items": {"type": "string"}},
        "purpose": {"type": "string"},
    },
    "required": ["path", "functions", "purpose"],
    "additionalProperties": False,
}

FULL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "feature_name": {"type": "string"},
        "summary": {"type": "string"},
        "capabilities": {"type": "array", "items": {"type": "string"}},
        "architecture": {"type": "string"},
        "design_decisions": {"type": "array", "items": {"type": "string"}},
        "limitations": {"type": "array", "items": {"type": "string"}},
        "dependencies": {"type": "array", "items": {"type": "string"}},
        "integration_points": {"type": "array", "items": {"type": "string"}},
        "key_files": {"type": "array", "items": _KEY_FILE_SCHEMA},
    },
    "required": [
        "feature_name",
        "summary",
        "capabilities",
        "architecture",
        "design_decisions",
        "limitations",
        "dependencies",
        "integration_points",
        "key_files",
    ],
    "additionalProperties": False,
}

SMALL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "feature_name": {"type": "string"},
        "summary": {"type": "string"},
        "key_decisions": {"type": "array", "items": {"type": "string"}},
        "key_files": {"type": "array", "items": _KEY_FILE_SCHEMA},
    },
    "required": ["feature_name", "summary", "key_decisions", "key_files"],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Context formatting for LLM
# ---------------------------------------------------------------------------


def format_context_for_llm(ctx: AssembledContext) -> str:
    """Render assembled context as structured markdown for the LLM prompt.

    Organizes context into clear sections: Scope, Changed Symbols, Blast Radius,
    Processes and Communities, Developer Intent, and Code.
    """
    sections: list[str] = []

    # Scope
    sections.append(f"## Scope\n\n{ctx.scope_description}")
    sections.append(f"Changed files: {len(ctx.changed_files)}")
    sections.append(f"Changed symbols: {len(ctx.changed_symbols)}")
    if ctx.changed_files:
        sections.append("\nFiles:\n" + "\n".join(f"- {f}" for f in ctx.changed_files))

    # Changed Symbols
    if ctx.changed_symbols:
        sections.append("\n## Changed Symbols\n")
        for sym in ctx.changed_symbols:
            sections.append(f"- **{sym['name']}** ({sym['kind']}) in `{sym.get('file_path', '')}`")

    # Blast Radius
    if ctx.blast_radius:
        sections.append(f"\n## Blast Radius ({len(ctx.blast_radius)} affected symbols)\n")
        for affected in ctx.blast_radius[:30]:  # Cap display at 30
            sections.append(
                f"- {affected['name']} ({affected['kind']}) in `{affected.get('file_path', '')}` "
                f"-- depth {affected.get('depth', '?')}, confidence {affected.get('confidence', '?')}"
            )
        if len(ctx.blast_radius) > 30:
            sections.append(f"- ...and {len(ctx.blast_radius) - 30} more")

    # Processes and Communities
    if ctx.processes or ctx.communities:
        sections.append("\n## Processes and Communities\n")
        if ctx.processes:
            sections.append("**Processes:** " + ", ".join(ctx.processes))
        if ctx.communities:
            sections.append("**Communities:** " + ", ".join(ctx.communities))

    # Developer Intent
    intent_parts: list[str] = []
    if ctx.commit_messages:
        intent_parts.append("### Commit Messages\n")
        for cm in ctx.commit_messages:
            intent_parts.append(f"- **{cm.get('sha', '')[:8]}**: {cm.get('subject', '')}")
            if cm.get("body"):
                intent_parts.append(f"  {cm['body'][:200]}")

    if ctx.pr_description:
        intent_parts.append("\n### PR Description\n")
        intent_parts.append(ctx.pr_description[:3000])

    if ctx.pr_comments:
        intent_parts.append("\n### PR Comments\n")
        for comment in ctx.pr_comments[:10]:
            intent_parts.append(f"- {comment[:300]}")

    if ctx.intent_results:
        intent_parts.append("\n### Intent Search Results\n")
        for ir in ctx.intent_results[:10]:
            if isinstance(ir, dict):
                content = ir.get("content", ir.get("fields", {}).get("content", ""))
                if content:
                    sections.append(f"- {str(content)[:200]}")

    if intent_parts:
        sections.append("\n## Developer Intent\n")
        sections.extend(intent_parts)

    # Code
    code_parts: list[str] = []

    if ctx.entry_points:
        code_parts.append("### Entry Points\n")
        for ep in ctx.entry_points:
            code_parts.append(f"**{ep['name']}** ({ep['kind']}) in `{ep.get('file_path', '')}`")
            if ep.get("decorators"):
                code_parts.append(f"Decorators: {ep['decorators']}")
            if ep.get("parameters"):
                code_parts.append(f"Parameters: {ep['parameters']}")
            if ep.get("source"):
                code_parts.append(f"```python\n{ep['source']}\n```")
            code_parts.append("")

    if ctx.key_functions:
        code_parts.append("### Key Functions\n")
        for kf in ctx.key_functions:
            code_parts.append(f"**{kf['name']}** ({kf['kind']}) in `{kf.get('file_path', '')}`")
            if kf.get("parameters"):
                code_parts.append(f"Parameters: {kf['parameters']}")
            if kf.get("docstring"):
                code_parts.append(f"Docstring: {kf['docstring'][:200]}")
            if kf.get("source"):
                code_parts.append(f"```python\n{kf['source']}\n```")
            code_parts.append("")

    if ctx.helper_metadata:
        code_parts.append("### Helper Functions (metadata only)\n")
        for hm in ctx.helper_metadata:
            doc = f" -- {hm['docstring'][:100]}" if hm.get("docstring") else ""
            code_parts.append(f"- **{hm['name']}** ({hm['kind']}) in `{hm.get('file_path', '')}`{doc}")

    if code_parts:
        sections.append("\n## Code\n")
        sections.extend(code_parts)

    return "\n".join(sections)


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------


def render_markdown(result: dict[str, Any], ctx: AssembledContext) -> str:
    """Convert structured JSON synthesis result into a markdown document.

    Renders with enriched YAML frontmatter (title, date, scope, scope_type,
    slug, tags, changed_files list, key_symbols list) and section-appropriate
    formatting.  Handles both FULL_SCHEMA and SMALL_SCHEMA results.
    """
    feature_name = result.get("feature_name", "Untitled Feature")
    slug = re.sub(r"[^a-z0-9-]", "", feature_name.lower().replace(" ", "-")).strip("-")
    if not slug:
        slug = "feature"
    date_str = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")

    # Infer scope type from scope description
    scope_desc = ctx.scope_description
    if scope_desc.startswith("PR"):
        scope_type = "pr"
    elif "recent" in scope_desc.lower():
        scope_type = "recent"
    else:
        scope_type = "range"

    # Tags from communities (deduplicated, preserving order)
    tags = list(dict.fromkeys(ctx.communities))

    # Key symbols (first 10 symbol names)
    key_symbols = [s["name"] for s in ctx.changed_symbols[:10]]

    # Detect schema type based on available fields
    is_full = "capabilities" in result

    # YAML frontmatter -- enriched with lists
    parts: list[str] = [
        "---",
        f'title: "{feature_name}"',
        f"date: {date_str}",
        f'scope: "{scope_desc}"',
        f"scope_type: {scope_type}",
        f"slug: {slug}",
    ]

    # Tags as YAML list
    if tags:
        parts.append("tags:")
        for tag in tags:
            parts.append(f"  - {tag}")
    else:
        parts.append("tags: []")

    # Changed files as YAML list (full paths, not count)
    if ctx.changed_files:
        parts.append("changed_files:")
        for f in ctx.changed_files:
            parts.append(f"  - {f}")
    else:
        parts.append("changed_files: []")

    # Key symbols as YAML list
    if key_symbols:
        parts.append("key_symbols:")
        for sym in key_symbols:
            parts.append(f"  - {sym}")
    else:
        parts.append("key_symbols: []")

    parts.extend(
        [
            "---",
            "",
            f"# {feature_name}",
            "",
        ]
    )

    # Summary (always present)
    parts.append(result.get("summary", ""))
    parts.append("")

    if is_full:
        # Full schema rendering -- all 8 sections

        # Capabilities
        capabilities = result.get("capabilities", [])
        if capabilities:
            parts.append("## Capabilities")
            parts.append("")
            for cap in capabilities:
                parts.append(f"- {cap}")
            parts.append("")

        # Architecture
        architecture = result.get("architecture", "")
        if architecture:
            parts.append("## Architecture")
            parts.append("")
            parts.append(architecture)
            parts.append("")

        # Design Decisions
        decisions = result.get("design_decisions", [])
        if decisions:
            parts.append("## Design Decisions")
            parts.append("")
            for dec in decisions:
                parts.append(f"- {dec}")
            parts.append("")

        # Limitations
        limitations = result.get("limitations", [])
        if limitations:
            parts.append("## Limitations")
            parts.append("")
            for lim in limitations:
                parts.append(f"- {lim}")
            parts.append("")

        # Dependencies
        dependencies = result.get("dependencies", [])
        if dependencies:
            parts.append("## Dependencies")
            parts.append("")
            for dep in dependencies:
                parts.append(f"- {dep}")
            parts.append("")

        # Integration Points
        integration = result.get("integration_points", [])
        if integration:
            parts.append("## Integration Points")
            parts.append("")
            for ip in integration:
                parts.append(f"- {ip}")
            parts.append("")
    else:
        # Small schema rendering -- key_decisions
        decisions = result.get("key_decisions", [])
        if decisions:
            parts.append("## Key Decisions")
            parts.append("")
            for dec in decisions:
                parts.append(f"- {dec}")
            parts.append("")

    # Key Files (always present)
    key_files = result.get("key_files", [])
    if key_files:
        parts.append("## Key Files")
        parts.append("")
        for kf in key_files:
            path = kf.get("path", "")
            purpose = kf.get("purpose", "")
            functions = kf.get("functions", [])
            parts.append(f"### `{path}`")
            parts.append("")
            if purpose:
                parts.append(purpose)
                parts.append("")
            if functions:
                parts.append("Functions: " + ", ".join(f"`{fn}`" for fn in functions))
                parts.append("")

    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Wikilink insertion
# ---------------------------------------------------------------------------


def insert_wikilinks(
    markdown: str,
    slug: str,
    index_items: list[tuple[str, dict[str, Any]]],
) -> str:
    """Append a ``## Related Features`` section with [[wikilinks]] for related features.

    Finds features that share changed_files with the current feature and
    adds wikilinks for up to 10 related features.  If no related features
    are found, the markdown is returned unchanged.

    Args:
        markdown: The full markdown content (with frontmatter).
        slug: Slug of the current feature (excluded from results).
        index_items: List of ``(slug, metadata)`` tuples from FeatureIndex.items().

    Returns:
        Markdown with appended Related Features section (or unchanged).
    """
    # Parse this feature's changed_files from the markdown frontmatter
    from code_intel.synthesis.store import _parse_frontmatter

    fm, _ = _parse_frontmatter(markdown)
    our_files = set(fm.get("changed_files", []) if isinstance(fm.get("changed_files"), list) else [])

    if not our_files:
        return markdown

    # Find related features by shared changed_files
    related: list[tuple[str, str, int]] = []  # (slug, title, shared_count)
    for other_slug, meta in index_items:
        if other_slug == slug:
            continue
        other_files = meta.get("changed_files", [])
        if not isinstance(other_files, list):
            continue
        shared = len(our_files & set(other_files))
        if shared > 0:
            title = meta.get("title", other_slug)
            related.append((other_slug, title, shared))

    if not related:
        return markdown

    # Sort by shared file count descending, cap at 10
    related.sort(key=lambda x: x[2], reverse=True)
    related = related[:10]

    # Build the Related Features section
    lines = ["", "## Related Features", ""]
    for rel_slug, title, shared in related:
        lines.append(f"- [[{rel_slug}]] -- {title} ({shared} shared files)")
    lines.append("")

    return markdown.rstrip("\n") + "\n" + "\n".join(lines)
