"""A scope ("fe", "be") keeps the results of one repository, in a Cypher query and in a list that is already there."""

from __future__ import annotations

import json

import pytest

from code_intel.db import _derive_repo
from code_intel.mcp.scope import ScopeType, build_scope_clause, filter_results_by_scope
from code_intel.mcp.surface import enabled_tools, instructions
from code_intel.mcp.tools import dead_code
from code_intel.mcp.tools.query import format_query_results
from search.hybrid import SearchResult

APP = "frontend/src/App.tsx:App:Component"
LOGIN = "shop/auth.py:login:Function"


@pytest.mark.parametrize(
    ("node", "metadata", "repo"),
    [(APP, None, "fe"), (LOGIN, None, "be"), (APP, json.dumps({"repo": "shop"}), "shop")],
    ids=["the frontend's folder", "any other folder", "a [[repos]] build names it"],
)
def test_a_node_belongs_to_one_repository(node: str, metadata: str | None, repo: str) -> None:
    assert _derive_repo(node, node.rsplit(":", 1)[1], metadata) == repo


@pytest.mark.parametrize(("scope", "kept"), [("fe", [APP]), ("be", [LOGIN]), (None, [APP, LOGIN]), ("cross", [APP, LOGIN])])
def test_a_scope_keeps_its_repository_and_a_word_that_is_none_keeps_all(scope: ScopeType, kept: list[str]) -> None:
    """Only feature-flag nodes ever were "cross". Whoever still sends it must not read that nothing is affected."""
    condition = (" AND sym.repo = :only", {"only": scope}) if len(kept) == 1 else ("", {})
    assert build_scope_clause("sym", scope, param_name="only") == condition
    assert filter_results_by_scope([{"id": APP}, {"id": LOGIN}], scope, node_id_attr="id") == [{"id": node} for node in kept]


def test_dead_code_takes_the_removed_scope_for_every_language() -> None:
    assert dead_code._languages(None, "cross") is None  # it refuses any other word that it does not know


def test_search_results_of_two_repositories_get_a_section_each_and_a_scope_leaves_one() -> None:
    found = [SearchResult(node_id=node, score=0.9, bm25_rank=1, semantic_rank=None, text_snippet="") for node in (APP, LOGIN)]
    both = format_query_results(found, None, "", include_hints=False)
    assert both.index("## Backend") < both.index("login") < both.index("## Frontend") < both.index("App")
    one = format_query_results(found, None, "", include_hints=False, scope="fe")
    assert "App" in one and "login" not in one


def test_the_instructions_say_what_a_scope_takes_when_a_tool_has_one() -> None:
    said = instructions(enabled_tools({"CODE_INTEL_TOOLS": "core,dead_code"}))
    assert "scope" in said and "'fe'" in said and "'be'" in said, said
