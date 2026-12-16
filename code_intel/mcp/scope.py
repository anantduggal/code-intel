"""Shared scope utilities for repo-scoped filtering.

Provides Cypher clause generation, result partitioning, and output
formatting for the repo-scoped MCP tools.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal

# Type alias for the scope parameter accepted by all MCP tools.
ScopeType = Literal["fe", "be", "cross"] | None

# Valid scope values for validation.
SCOPE_VALUES = ("fe", "be", "cross")

# Display labels and ordering for repo sections (be, fe, cross per CONTEXT.md).
_REPO_LABELS: dict[str, str] = {
    "be": "Backend",
    "fe": "Frontend",
    "cross": "Cross-repo",
}
_REPO_ORDER: list[str] = ["be", "fe", "cross"]


def build_scope_clause(
    node_alias: str,
    scope: ScopeType,
    param_name: str = "scope",
) -> tuple[str, dict[str, Any]]:
    """Generate a parameterized Cypher WHERE fragment for repo filtering.

    Args:
        node_alias: The Cypher node alias (e.g. "n", "sym").
        scope: The repo scope to filter by, or None for no filter.
        param_name: The Cypher parameter name (default "scope").

    Returns:
        Tuple of (clause_string, params_dict). Empty if scope is None
        or invalid. Leading space before AND for safe concatenation.
    """
    if scope is None or scope not in SCOPE_VALUES:
        return ("", {})
    return (f" AND {node_alias}.repo = ${param_name}", {param_name: scope})


def partition_results_by_repo(
    results: list[dict[str, Any]],
    repo_key: str = "repo",
) -> dict[str, list[dict[str, Any]]]:
    """Group results by their repo field.

    Args:
        results: List of result dicts containing a repo field.
        repo_key: The key name for the repo value (default "repo").

    Returns:
        Dict with only non-empty repo keys mapped to their result lists.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in results:
        repo = item.get(repo_key, "")
        if repo:
            grouped.setdefault(repo, []).append(item)
    return grouped


def format_repo_sections(
    items: list[dict[str, Any]],
    format_item: Callable[[dict[str, Any]], str],
    repo_key: str = "repo",
) -> str:
    """Format items as markdown sections grouped by repo.

    Sections appear in order: Backend, Frontend, Cross-repo.
    Empty sections are omitted.

    Args:
        items: List of result dicts containing a repo field.
        format_item: Callable that formats a single item as a string.
        repo_key: The key name for the repo value (default "repo").

    Returns:
        Markdown string with ## headers per repo section.
    """
    grouped = partition_results_by_repo(items, repo_key)
    parts: list[str] = []

    for repo in _REPO_ORDER:
        section_items = grouped.get(repo)
        if not section_items:
            continue
        label = _REPO_LABELS[repo]
        parts.append(f"## {label} ({len(section_items)} results)")
        for item in section_items:
            parts.append(format_item(item))
        parts.append("")  # blank line after section

    return "\n".join(parts)


def filter_results_by_scope(
    results: list[Any],
    scope: ScopeType,
    node_id_attr: str = "node_id",
) -> list[Any]:
    """Filter search results by repo scope using node_id prefix.

    For BM25 search results that aren't Cypher-based. Uses node_id
    prefix conventions:
    - "fe": keep items where node_id starts with "frontend/"
    - "be": keep items where node_id does NOT start with "frontend/" and NOT "flag:"
    - "cross": keep items where node_id starts with "flag:"
    - None: return all results unchanged

    Args:
        results: List of result dicts (or objects with node_id_attr).
        scope: The repo scope to filter by, or None for no filter.
        node_id_attr: The attribute/key name for node_id (default "node_id").

    Returns:
        Filtered list of results.
    """
    if scope is None:
        return results

    filtered: list[Any] = []
    for item in results:
        node_id = item.get(node_id_attr, "") if isinstance(item, dict) else getattr(item, node_id_attr, "")

        if scope == "fe":
            if node_id.startswith("frontend/"):
                filtered.append(item)
        elif scope == "be":
            if not node_id.startswith("frontend/") and not node_id.startswith("flag:"):
                filtered.append(item)
        elif scope == "cross":
            if node_id.startswith("flag:"):
                filtered.append(item)

    return filtered
