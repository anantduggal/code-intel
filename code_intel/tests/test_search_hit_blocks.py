"""How query_intent and query_feature show one search hit: a heading, a score line, the fields it has, a snippet."""

from __future__ import annotations

import pytest

from code_intel.mcp.formatting import present_fields
from code_intel.mcp.tools import query_feature, query_intent

SHA = "0123456789abcdef0123456789abcdef01234567"


def intent_block(**fields) -> str:
    return query_intent._format_hit({"_id": "commit:abc", "_score": 0.87654, "fields": fields})


def feature_block(**fields) -> str:
    return query_feature._format_hit({"_score": 0.5, "fields": fields})


# -- query_intent -------------------------------------------------------------------------------------------------


def test_an_intent_hit_shows_every_field_it_has_in_a_fixed_order():
    block = intent_block(
        source_type="commit",
        commit_sha=SHA,
        pr_number=42,
        author="Dana",
        date="2026-01-02",
        linear_issue_id="ENG-7",
        notion_page_id="n1",
        match_confidence="high",
        raw_text="Why we cache.",
    )
    assert block == (
        "### commit:abc\n"
        "**source:** commit | **score:** 0.877\n"
        "commit: `0123456789` | PR: #42 | author: Dana | date: 2026-01-02\n"
        "**provenance:** commit `0123456789` -> PR #42 -> Linear ENG-7 -> Notion doc\n"
        "**match confidence:** high\n"
        "\n> Why we cache."
    )


def test_a_provenance_chain_needs_two_links():
    assert "provenance" not in intent_block(commit_sha=SHA)
    assert "provenance" not in intent_block(notion_page_id="n1")
    assert "**provenance:** commit `0123456789` -> Notion doc" in intent_block(commit_sha=SHA, notion_page_id="n1")
    assert "**provenance:** Linear ENG-7 -> Notion doc" in intent_block(linear_issue_id="ENG-7", notion_page_id="n1")


def test_empty_fields_are_left_out_and_a_hit_with_none_is_two_lines():
    assert intent_block(source_type="comment", author="", date=None, pr_number=0, raw_text="") == (
        "### commit:abc\n**source:** comment | **score:** 0.877"
    )
    assert "author: Dana" in intent_block(author="Dana", date="") and "date:" not in intent_block(author="Dana")


def test_an_intent_snippet_is_cut_at_500_characters():
    block = intent_block(raw_text="x" * 600)
    assert block.endswith("\n> " + "x" * 500)


def test_a_flat_hit_and_missing_names_read_as_question_marks():
    assert query_intent._format_hit({"source_type": "pr_review"}).splitlines()[:2] == [
        "### ?",
        "**source:** pr_review | **score:** 0.000",
    ]
    assert query_intent._format_hit({"fields": {"_id": "inner"}}).startswith("### inner\n**source:** ? | ")
    assert query_intent._format_hit({"_id": "outer", "fields": {"_id": "inner"}}).startswith("### outer\n")


def test_long_values_are_shown_whole_and_only_a_sha_is_cut():
    long = "x" * 30
    block = intent_block(commit_sha=SHA, pr_number="0042", author=long, date=long, linear_issue_id=long, notion_page_id=long)
    assert f"commit: `0123456789` | PR: #0042 | author: {long} | date: {long}" in block
    assert f"**provenance:** commit `0123456789` -> PR #0042 -> Linear {long} -> Notion doc" in block


def test_a_falsy_match_confidence_is_left_out_and_any_snippet_is_shown_as_text():
    assert "match confidence" not in intent_block(match_confidence=0)
    assert intent_block(raw_text=12345).endswith("\n> 12345")


# -- query_feature ------------------------------------------------------------------------------------------------


def test_a_feature_hit_shows_its_name_section_slug_and_meta():
    block = feature_block(
        feature_slug="checkout",
        feature_name="Checkout",
        section="Overview",
        date="2026-01-02",
        scope_type="be",
        content="How checkout works.",
    )
    assert block.splitlines() == [
        "### Checkout -- Overview",
        "**slug:** checkout | **score:** 0.500",
        "date: 2026-01-02 | scope: be",
        "",
        "> How checkout works.",
    ]


def test_a_feature_hit_falls_back_to_its_slug_and_leaves_out_what_it_lacks():
    assert feature_block(feature_slug="checkout") == "### checkout -- ?\n**slug:** checkout | **score:** 0.500"
    assert feature_block(date="2026-01-02", scope_type="").endswith("**score:** 0.500\ndate: 2026-01-02")
    assert feature_block(content="y" * 600).endswith("\n> " + "y" * 500)


def test_a_flat_feature_hit_without_a_score_and_long_meta():
    long = "z" * 30
    block = query_feature._format_hit({"feature_slug": "s", "section": "Use", "date": long, "scope_type": long})
    assert block == f"### s -- Use\n**slug:** s | **score:** 0.000\ndate: {long} | scope: {long}"


# -- the shared helper ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("falsy", [None, "", 0, False, []])
def test_present_fields_keeps_the_tables_order_and_skips_falsy_values(falsy):
    shown = (("b", lambda v: f"b={v}"), ("a", lambda v: f"a={v}"), ("c", lambda v: f"c={v}"))
    assert present_fields({"a": 1, "b": 2, "c": falsy}, shown) == ["b=2", "a=1"]
    assert present_fields({}, shown) == []
