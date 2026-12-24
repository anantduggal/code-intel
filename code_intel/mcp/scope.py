"""Shared scope utilities for repo-scoped filtering.

A condition for a query, and a filter for results that are already there, for
the repo-scoped MCP tools.
"""

from __future__ import annotations

from typing import Any, Literal

# Type alias for the scope parameter accepted by all MCP tools.
ScopeType = Literal["fe", "be"] | None

# Valid scope values for validation.
SCOPE_VALUES = ("fe", "be")

# Display labels and ordering for repo sections (be, fe per CONTEXT.md).
_REPO_LABELS: dict[str, str] = {
    "be": "Backend",
    "fe": "Frontend",
}
_REPO_ORDER: list[str] = ["be", "fe"]


def build_scope_clause(
    node_alias: str,
    scope: ScopeType,
    param_name: str = "scope",
) -> tuple[str, dict[str, Any]]:
    """A condition for repo filtering, to add to a WHERE.

    Args:
        node_alias: What the query calls the symbol (e.g. "a").
        scope: The repo scope to filter by, or None for no filter.
        param_name: The parameter's name (default "scope").

    Returns:
        Tuple of (clause_string, params_dict). Empty if scope is None
        or invalid. Leading space before AND for safe concatenation.
    """
    if scope is None or scope not in SCOPE_VALUES:
        return ("", {})
    return (f" AND {node_alias}.repo = :{param_name}", {param_name: scope})


def filter_results_by_scope(
    results: list[Any],
    scope: ScopeType,
    node_id_attr: str = "node_id",
) -> list[Any]:
    """Filter search results by repo scope using node_id prefix.

    For BM25 search results, which come from no query. Uses node_id
    prefix conventions:
    - "fe": keep items where node_id starts with "frontend/"
    - "be": keep items where node_id does NOT start with "frontend/"
    - None, or any other word: return all results unchanged, as :func:`build_scope_clause` filters nothing then

    Args:
        results: List of result dicts (or objects with node_id_attr).
        scope: The repo scope to filter by, or None for no filter.
        node_id_attr: The attribute/key name for node_id (default "node_id").

    Returns:
        Filtered list of results.
    """
    if scope not in SCOPE_VALUES:
        return results

    filtered: list[Any] = []
    for item in results:
        node_id = item.get(node_id_attr, "") if isinstance(item, dict) else getattr(item, node_id_attr, "")

        if scope == "fe":
            if node_id.startswith("frontend/"):
                filtered.append(item)
        elif scope == "be":
            if not node_id.startswith("frontend/"):
                filtered.append(item)

    return filtered
