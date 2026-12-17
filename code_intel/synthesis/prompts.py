"""Prompt templates and JSON schemas for feature documentation synthesis.

Contains the system prompt for Claude, adaptive JSON schemas (SMALL_SCHEMA and
FULL_SCHEMA), context formatting for LLM consumption, and markdown rendering
for synthesis output.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, fields
from datetime import UTC, datetime
from typing import Any, NamedTuple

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
    Processes and Communities, Developer Intent, and Code. A section is left out when the context has nothing for
    it (one exception: see the intent search results below).
    """
    sections = _scope_lines(ctx)
    _add_changed_symbols(sections, ctx.changed_symbols)
    _add_blast_radius(sections, ctx.blast_radius)
    _add_processes(sections, ctx)
    intent = _intent_lines(ctx)
    # Known bug, kept so the prompt is unchanged: the intent search results are written here, above the Developer
    # Intent heading, while their "### Intent Search Results" heading (from _intent_lines) goes under it, with
    # nothing after it.
    _add_intent_search(sections, ctx.intent_results)
    if intent:
        sections.append("\n## Developer Intent\n")
        sections += intent
    code: list[str] = []
    _add_entry_points(code, ctx.entry_points)
    _add_key_functions(code, ctx.key_functions)
    _add_helpers(code, ctx.helper_metadata)
    if code:
        sections.append("\n## Code\n")
        sections += code
    return "\n".join(sections)


_BLAST_SHOWN = 30  # affected symbols listed; the rest are counted


def _scope_lines(ctx: AssembledContext) -> list[str]:
    lines = [
        f"## Scope\n\n{ctx.scope_description}",
        f"Changed files: {len(ctx.changed_files)}",
        f"Changed symbols: {len(ctx.changed_symbols)}",
    ]
    if ctx.changed_files:
        lines.append("\nFiles:\n" + "\n".join(f"- {f}" for f in ctx.changed_files))
    return lines


def _add_changed_symbols(lines: list[str], symbols: list[dict[str, Any]]) -> None:
    if not symbols:
        return
    lines.append("\n## Changed Symbols\n")
    lines += [f"- **{s['name']}** ({s['kind']}) in `{s.get('file_path', '')}`" for s in symbols]


def _add_blast_radius(lines: list[str], affected: list[dict[str, Any]]) -> None:
    """The first 30 affected symbols with their depth and confidence, and a count of the rest."""
    if not affected:
        return
    lines.append(f"\n## Blast Radius ({len(affected)} affected symbols)\n")
    lines += [
        f"- {a['name']} ({a['kind']}) in `{a.get('file_path', '')}` -- depth {a.get('depth', '?')}, confidence {a.get('confidence', '?')}"
        for a in affected[:_BLAST_SHOWN]
    ]
    if len(affected) > _BLAST_SHOWN:
        lines.append(f"- ...and {len(affected) - _BLAST_SHOWN} more")


def _add_processes(lines: list[str], ctx: AssembledContext) -> None:
    if not (ctx.processes or ctx.communities):
        return
    lines.append("\n## Processes and Communities\n")
    if ctx.processes:
        lines.append("**Processes:** " + ", ".join(ctx.processes))
    if ctx.communities:
        lines.append("**Communities:** " + ", ".join(ctx.communities))


def _intent_lines(ctx: AssembledContext) -> list[str]:
    """The Developer Intent lines: the commit messages (bodies cut to 200 characters), the PR description (cut to
    3,000), the first 10 PR comments (300 each), and the heading of the intent search results, whose lines are
    written elsewhere (see format_context_for_llm)."""
    lines: list[str] = []
    if ctx.commit_messages:
        lines.append("### Commit Messages\n")
        for cm in ctx.commit_messages:
            lines.append(f"- **{cm.get('sha', '')[:8]}**: {cm.get('subject', '')}")
            if cm.get("body"):
                lines.append(f"  {cm['body'][:200]}")
    if ctx.pr_description:
        lines += ["\n### PR Description\n", ctx.pr_description[:3000]]
    if ctx.pr_comments:
        lines.append("\n### PR Comments\n")
        lines += [f"- {comment[:300]}" for comment in ctx.pr_comments[:10]]
    if ctx.intent_results:
        lines.append("\n### Intent Search Results\n")
    return lines


def _add_intent_search(lines: list[str], results: list[dict[str, Any]]) -> None:
    """The first 10 results' text, each cut to 200 characters.

    A dict result's text is its ``content``; only when it has no ``content`` key, its ``fields``' ``content`` (that
    fallback is evaluated either way, so a non-dict ``fields`` raises). A result with empty text, or one that is not
    a dict, is skipped.
    """
    if not results:
        return
    for ir in results[:10]:
        if isinstance(ir, dict):
            content = ir.get("content", ir.get("fields", {}).get("content", ""))
            if content:
                lines.append(f"- {str(content)[:200]}")


def _add_entry_points(lines: list[str], entry_points: list[dict[str, Any]]) -> None:
    """Each entry point: name, decorators, parameters, its source in a fenced block, then a blank line."""
    if not entry_points:
        return
    lines.append("### Entry Points\n")
    for ep in entry_points:
        lines.append(f"**{ep['name']}** ({ep['kind']}) in `{ep.get('file_path', '')}`")
        if ep.get("decorators"):
            lines.append(f"Decorators: {ep['decorators']}")
        if ep.get("parameters"):
            lines.append(f"Parameters: {ep['parameters']}")
        if ep.get("source"):
            lines.append(f"```python\n{ep['source']}\n```")
        lines.append("")


def _add_key_functions(lines: list[str], key_functions: list[dict[str, Any]]) -> None:
    """Each key function: name, parameters, docstring (cut to 200 characters), source, then a blank line."""
    if not key_functions:
        return
    lines.append("### Key Functions\n")
    for kf in key_functions:
        lines.append(f"**{kf['name']}** ({kf['kind']}) in `{kf.get('file_path', '')}`")
        if kf.get("parameters"):
            lines.append(f"Parameters: {kf['parameters']}")
        if kf.get("docstring"):
            lines.append(f"Docstring: {kf['docstring'][:200]}")
        if kf.get("source"):
            lines.append(f"```python\n{kf['source']}\n```")
        lines.append("")


def _add_helpers(lines: list[str], helpers: list[dict[str, Any]]) -> None:
    """Helpers are listed without their source: name, kind, file, and the first 100 characters of the docstring."""
    if not helpers:
        return
    lines.append("### Helper Functions (metadata only)\n")
    for hm in helpers:
        doc = f" -- {hm['docstring'][:100]}" if hm.get("docstring") else ""
        lines.append(f"- **{hm['name']}** ({hm['kind']}) in `{hm.get('file_path', '')}`{doc}")


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------


class _Section(NamedTuple):
    """One body section of a result schema: the result key it shows, and its heading."""

    key: str
    heading: str
    bullets: bool  # a list, one bullet per item; else a block of text


_FULL_SECTIONS = (
    _Section("capabilities", "Capabilities", bullets=True),
    _Section("architecture", "Architecture", bullets=False),
    _Section("design_decisions", "Design Decisions", bullets=True),
    _Section("limitations", "Limitations", bullets=True),
    _Section("dependencies", "Dependencies", bullets=True),
    _Section("integration_points", "Integration Points", bullets=True),
)
_SMALL_SECTIONS = (_Section("key_decisions", "Key Decisions", bullets=True),)


def render_markdown(result: dict[str, Any], ctx: AssembledContext) -> str:
    """Convert structured JSON synthesis result into a markdown document.

    Renders with enriched YAML frontmatter (title, date, scope, scope_type,
    slug, tags, changed_files list, key_symbols list) and section-appropriate
    formatting.  Handles both FULL_SCHEMA and SMALL_SCHEMA results: a result with
    a ``capabilities`` key, even an empty one, is a full one. Empty sections are left out.
    """
    feature_name = result.get("feature_name", "Untitled Feature")
    parts = [*FeatureMeta.of(feature_name, ctx).yaml(), ""]
    parts += [f"# {feature_name}", "", result.get("summary", ""), ""]
    sections = _FULL_SECTIONS if "capabilities" in result else _SMALL_SECTIONS
    for section in sections:
        _add_section(parts, result.get(section.key), section)
    _add_key_files(parts, result.get("key_files", []))
    return "\n".join(parts)


@dataclass(frozen=True)  # the fields can't be rebound; the lists are shared, not copied
class FeatureMeta:
    """What a feature doc's front matter records: ``render_markdown`` writes it, and the store writes it again when it
    saves the doc. The store's JSON index entry is these fields but the slug (its key), plus a summary; each Pinecone
    record carries the title, date, scope type, tags and changed files."""

    title: str
    date: str  # today, UTC, ``YYYY-MM-DD``
    scope: str
    scope_type: str
    slug: str
    tags: list[str]
    changed_files: list[str]
    key_symbols: list[str]

    @classmethod
    def of(cls, feature_name: str, ctx: AssembledContext) -> FeatureMeta:
        """Tags are the communities, without repeats; key symbols are the first 10 changed symbols."""
        return cls(
            title=feature_name,
            slug=slugify(feature_name),
            date=datetime.now(tz=UTC).strftime("%Y-%m-%d"),
            scope=ctx.scope_description,
            scope_type=_scope_type(ctx.scope_description),
            tags=list(dict.fromkeys(ctx.communities)),
            changed_files=ctx.changed_files,
            key_symbols=[s["name"] for s in ctx.changed_symbols[:10]],
        )

    def as_dict(self) -> dict[str, Any]:
        """The fields by name, in order. Shallow: the lists are the record's own (``changed_files`` is the context's)."""
        return {f.name: getattr(self, f.name) for f in fields(self)}

    def yaml(self) -> list[str]:
        """The front matter's lines, ``---`` to ``---``. Title and scope are quoted; an empty list is written ``[]``."""
        lines = [
            "---",
            f'title: "{self.title}"',
            f"date: {self.date}",
            f'scope: "{self.scope}"',
            f"scope_type: {self.scope_type}",
            f"slug: {self.slug}",
        ]
        for key, items in (("tags", self.tags), ("changed_files", self.changed_files), ("key_symbols", self.key_symbols)):
            lines += [f"{key}:", *(f"  - {item}" for item in items)] if items else [f"{key}: []"]
        return [*lines, "---"]


def slugify(text: str, empty: str = "feature") -> str:
    """Lowercase; each space becomes a dash; every other character outside ``a-z0-9-`` is dropped; leading and
    trailing dashes are stripped. ``empty`` when nothing is left. Names a feature's doc, and its sections' Pinecone
    ids."""
    return re.sub(r"[^a-z0-9-]", "", text.lower().replace(" ", "-")).strip("-") or empty


def _scope_type(scope_description: str) -> str:
    """``pr``, ``recent`` or ``range``, read from how the assembler words the scope: "PR #12", "recent changes",
    "commits a..b" or "ref v1" (the last two are both ``range``)."""
    if scope_description.startswith("PR"):
        return "pr"
    return "recent" if "recent" in scope_description.lower() else "range"


def _add_section(lines: list[str], value: Any, section: _Section) -> None:
    """The section's heading and value; nothing when the value is empty."""
    if not value:
        return
    lines += [f"## {section.heading}", ""]
    if section.bullets:
        lines += [f"- {item}" for item in value]
    else:
        lines.append(value)
    lines.append("")


def _add_key_files(lines: list[str], key_files: list[dict[str, Any]]) -> None:
    """Each key file: its path as a heading, what it is for, and its functions."""
    if not key_files:
        return
    lines += ["## Key Files", ""]
    for kf in key_files:
        path, purpose, functions = kf.get("path", ""), kf.get("purpose", ""), kf.get("functions", [])
        lines.append(f"### `{path}`")
        lines.append("")
        if purpose:
            lines.append(purpose)
            lines.append("")
        if functions:
            lines.append("Functions: " + ", ".join(f"`{fn}`" for fn in functions))
            lines.append("")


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
    # Imported here: the store imports this module when it loads.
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
