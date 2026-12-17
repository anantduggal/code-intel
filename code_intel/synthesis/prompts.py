"""Prompt templates and JSON schemas for feature documentation synthesis.

Contains the system prompt for Claude, adaptive JSON schemas (SMALL_SCHEMA and
FULL_SCHEMA), context formatting for LLM consumption, and markdown rendering
for synthesis output.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Any

from code_intel.synthesis.assembler import AssembledContext

# ---------------------------------------------------------------------------
# Feature size classification thresholds
# ---------------------------------------------------------------------------

SMALL_THRESHOLD = 5  # symbols: <= this -> small schema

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
    Processes and Communities, Developer Intent, and Code. A section with nothing in it is left out.
    """
    head = [*_scope_lines(ctx), *_changed_symbol_lines(ctx), *_blast_radius_lines(ctx), *_process_lines(ctx)]
    intent, intent_search = _intent_lines(ctx)
    # Known bug, kept so the prompt is unchanged: the intent search results land here, above the Developer Intent
    # heading, while their "### Intent Search Results" heading goes under it.
    tail = [*_titled("\n## Developer Intent\n", intent), *_titled("\n## Code\n", _code_lines(ctx))]
    return "\n".join([*head, *intent_search, *tail])


_BLAST_SHOWN = 30  # affected symbols listed; the rest are counted
# The optional fields of a code block, in order: the symbol's key, its label, and how many characters are kept
# (None: all).
_ENTRY_POINT_FIELDS: tuple[tuple[str, str, int | None], ...] = (("decorators", "Decorators", None), ("parameters", "Parameters", None))
_KEY_FUNCTION_FIELDS: tuple[tuple[str, str, int | None], ...] = (("parameters", "Parameters", None), ("docstring", "Docstring", 200))


def _titled(heading: str, lines: list[str]) -> list[str]:
    """``heading`` then ``lines``, or nothing when there are no lines."""
    return [heading, *lines] if lines else []


def _scope_lines(ctx: AssembledContext) -> list[str]:
    lines = [
        f"## Scope\n\n{ctx.scope_description}",
        f"Changed files: {len(ctx.changed_files)}",
        f"Changed symbols: {len(ctx.changed_symbols)}",
    ]
    if ctx.changed_files:
        lines.append("\nFiles:\n" + "\n".join(f"- {f}" for f in ctx.changed_files))
    return lines


def _changed_symbol_lines(ctx: AssembledContext) -> list[str]:
    symbols = [f"- **{sym['name']}** ({sym['kind']}) in `{sym.get('file_path', '')}`" for sym in ctx.changed_symbols]
    return _titled("\n## Changed Symbols\n", symbols)


def _blast_radius_lines(ctx: AssembledContext) -> list[str]:
    """The first 30 affected symbols with their depth and confidence, and a count of the rest."""
    if not ctx.blast_radius:
        return []
    lines = [f"\n## Blast Radius ({len(ctx.blast_radius)} affected symbols)\n"]
    lines += [
        f"- {affected['name']} ({affected['kind']}) in `{affected.get('file_path', '')}` "
        f"-- depth {affected.get('depth', '?')}, confidence {affected.get('confidence', '?')}"
        for affected in ctx.blast_radius[:_BLAST_SHOWN]
    ]
    if len(ctx.blast_radius) > _BLAST_SHOWN:
        lines.append(f"- ...and {len(ctx.blast_radius) - _BLAST_SHOWN} more")
    return lines


def _process_lines(ctx: AssembledContext) -> list[str]:
    named = (("Processes", ctx.processes), ("Communities", ctx.communities))
    return _titled("\n## Processes and Communities\n", [f"**{label}:** " + ", ".join(names) for label, names in named if names])


def _intent_lines(ctx: AssembledContext) -> tuple[list[str], list[str]]:
    """The Developer Intent lines, and apart from them, the intent search results (see format_context_for_llm).

    Commit bodies are cut to 200 characters, the PR description to 3,000, the first 10 PR comments to 300 each, and
    the first 10 intent search results to 200.
    """
    lines = _titled("### Commit Messages\n", _commit_lines(ctx.commit_messages))
    lines += _titled("\n### PR Description\n", [ctx.pr_description[:3000]] if ctx.pr_description else [])
    lines += _titled("\n### PR Comments\n", [f"- {comment[:300]}" for comment in ctx.pr_comments[:10]])
    if ctx.intent_results:
        lines.append("\n### Intent Search Results\n")
    return lines, _intent_search_lines(ctx.intent_results)


def _commit_lines(commits: list[dict[str, str]]) -> list[str]:
    lines: list[str] = []
    for cm in commits:
        lines.append(f"- **{cm.get('sha', '')[:8]}**: {cm.get('subject', '')}")
        if cm.get("body"):
            lines.append(f"  {cm['body'][:200]}")
    return lines


def _intent_search_lines(results: list[dict[str, Any]]) -> list[str]:
    """A result's text is its ``content``, or its ``fields``' ``content``; a result with none is skipped."""
    lines: list[str] = []
    for ir in results[:10]:
        if isinstance(ir, dict):
            content = ir.get("content", ir.get("fields", {}).get("content", ""))
            if content:
                lines.append(f"- {str(content)[:200]}")
    return lines


def _code_lines(ctx: AssembledContext) -> list[str]:
    return [
        *_titled("### Entry Points\n", _code_blocks(ctx.entry_points, _ENTRY_POINT_FIELDS)),
        *_titled("### Key Functions\n", _code_blocks(ctx.key_functions, _KEY_FUNCTION_FIELDS)),
        *_titled("### Helper Functions (metadata only)\n", [_helper_line(helper) for helper in ctx.helper_metadata]),
    ]


def _code_blocks(symbols: list[dict[str, Any]], fields: tuple[tuple[str, str, int | None], ...]) -> list[str]:
    """Each symbol: a name line, the ``fields`` it has, its source in a fenced block, then a blank line."""
    lines: list[str] = []
    for sym in symbols:
        lines.append(f"**{sym['name']}** ({sym['kind']}) in `{sym.get('file_path', '')}`")
        for key, label, keep in fields:
            if sym.get(key):
                lines.append(f"{label}: {sym[key] if keep is None else sym[key][:keep]}")
        if sym.get("source"):
            lines.append(f"```python\n{sym['source']}\n```")
        lines.append("")
    return lines


def _helper_line(helper: dict[str, Any]) -> str:
    """A helper is listed without its source: name, kind, file, and the first 100 characters of its docstring."""
    doc = f" -- {helper['docstring'][:100]}" if helper.get("docstring") else ""
    return f"- **{helper['name']}** ({helper['kind']}) in `{helper.get('file_path', '')}`{doc}"


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------

# The body sections of each result schema, in order: the result key, its heading, and whether the value is a list
# (one bullet per item) or a block of text.
_FULL_SECTIONS = (
    ("capabilities", "Capabilities", True),
    ("architecture", "Architecture", False),
    ("design_decisions", "Design Decisions", True),
    ("limitations", "Limitations", True),
    ("dependencies", "Dependencies", True),
    ("integration_points", "Integration Points", True),
)
_SMALL_SECTIONS = (("key_decisions", "Key Decisions", True),)


def render_markdown(result: dict[str, Any], ctx: AssembledContext) -> str:
    """Convert structured JSON synthesis result into a markdown document.

    Renders with enriched YAML frontmatter (title, date, scope, scope_type,
    slug, tags, changed_files list, key_symbols list) and section-appropriate
    formatting.  Handles both FULL_SCHEMA and SMALL_SCHEMA results: a result with
    ``capabilities`` is a full one. Empty sections are left out.
    """
    feature_name = result.get("feature_name", "Untitled Feature")
    parts = _frontmatter(feature_name, ctx)
    parts += [f"# {feature_name}", "", result.get("summary", ""), ""]
    for key, heading, is_list in _FULL_SECTIONS if "capabilities" in result else _SMALL_SECTIONS:
        parts += _section(result.get(key), heading, is_list)
    parts += _key_file_lines(result.get("key_files", []))
    return "\n".join(parts)


def _frontmatter(feature_name: str, ctx: AssembledContext) -> list[str]:
    """The YAML front matter, then a blank line. Tags are the communities, without repeats; key symbols are the
    first 10 changed symbols."""
    slug = _slug(feature_name)
    date_str = datetime.now(tz=UTC).strftime("%Y-%m-%d")
    return [
        "---",
        f'title: "{feature_name}"',
        f"date: {date_str}",
        f'scope: "{ctx.scope_description}"',
        f"scope_type: {_scope_type(ctx.scope_description)}",
        f"slug: {slug}",
        *_yaml_list("tags", list(dict.fromkeys(ctx.communities))),
        *_yaml_list("changed_files", ctx.changed_files),
        *_yaml_list("key_symbols", [s["name"] for s in ctx.changed_symbols[:10]]),
        "---",
        "",
    ]


def _slug(name: str) -> str:
    """Lowercase, spaces to dashes, everything else outside ``a-z0-9-`` dropped; "feature" when nothing is left."""
    return re.sub(r"[^a-z0-9-]", "", name.lower().replace(" ", "-")).strip("-") or "feature"


def _scope_type(scope_description: str) -> str:
    """``pr``, ``recent`` or ``range``, read from how the assembler worded the scope."""
    if scope_description.startswith("PR"):
        return "pr"
    return "recent" if "recent" in scope_description.lower() else "range"


def _yaml_list(key: str, items: list[str]) -> list[str]:
    return [f"{key}:", *(f"  - {item}" for item in items)] if items else [f"{key}: []"]


def _section(value: Any, heading: str, is_list: bool) -> list[str]:
    if not value:
        return []
    return [f"## {heading}", "", *([f"- {item}" for item in value] if is_list else [value]), ""]


def _key_file_lines(key_files: list[dict[str, Any]]) -> list[str]:
    """Each key file: its path as a heading, what it is for, and its functions."""
    if not key_files:
        return []
    lines = ["## Key Files", ""]
    for kf in key_files:
        path, purpose, functions = kf.get("path", ""), kf.get("purpose", ""), kf.get("functions", [])
        lines += [f"### `{path}`", ""]
        if purpose:
            lines += [purpose, ""]
        if functions:
            lines += ["Functions: " + ", ".join(f"`{fn}`" for fn in functions), ""]
    return lines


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
