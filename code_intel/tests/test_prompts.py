"""The feature-doc prompt and page: what format_context_for_llm tells the model, and how render_markdown writes its answer."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from code_intel.synthesis import prompts
from code_intel.synthesis.assembler import AssembledContext
from code_intel.synthesis.prompts import format_context_for_llm, render_markdown


def _context(**overrides: Any) -> AssembledContext:
    fields: dict[str, Any] = {
        "scope_description": "PR #7: discounted prices",
        "changed_files": [],
        "changed_symbols": [],
        "blast_radius": [],
        "processes": [],
        "communities": [],
        "commit_messages": [],
        "pr_description": "",
        "pr_comments": [],
        "intent_results": [],
        "entry_points": [],
        "key_functions": [],
        "helper_metadata": [],
    }
    return AssembledContext(**(fields | overrides))


def _symbol(name: str, **extra: Any) -> dict[str, Any]:
    return {"name": name, "kind": "Function", "file_path": "shop/cart.py", **extra}


# -- format_context_for_llm ---------------------------------------------------------------------------------------


def test_an_empty_context_gives_only_the_scope():
    assert format_context_for_llm(_context()) == "## Scope\n\nPR #7: discounted prices\nChanged files: 0\nChanged symbols: 0"


def test_each_part_of_the_context_has_its_section_in_order():
    ctx = _context(
        changed_files=["shop/cart.py"],
        changed_symbols=[_symbol("price_of")],
        blast_radius=[_symbol("checkout", depth=1, confidence=0.9)],
        processes=["checkout flow"],
        communities=["cart"],
        commit_messages=[{"sha": "0123456789abcdef", "subject": "discount prices", "body": "why"}],
        pr_description="Adds discounts.",
        pr_comments=["looks good"],
        entry_points=[_symbol("main", decorators="@click.command()", source="def main(): ...")],
        key_functions=[_symbol("price_of", parameters="product", docstring="The price.")],
        helper_metadata=[_symbol("round_cents", docstring="Round to cents.")],
    )
    assert format_context_for_llm(ctx) == "\n".join(
        [
            "## Scope\n\nPR #7: discounted prices",
            "Changed files: 1",
            "Changed symbols: 1",
            "\nFiles:\n- shop/cart.py",
            "\n## Changed Symbols\n",
            "- **price_of** (Function) in `shop/cart.py`",
            "\n## Blast Radius (1 affected symbols)\n",
            "- checkout (Function) in `shop/cart.py` -- depth 1, confidence 0.9",
            "\n## Processes and Communities\n",
            "**Processes:** checkout flow",
            "**Communities:** cart",
            "\n## Developer Intent\n",
            "### Commit Messages\n",
            "- **01234567**: discount prices",
            "  why",
            "\n### PR Description\n",
            "Adds discounts.",
            "\n### PR Comments\n",
            "- looks good",
            "\n## Code\n",
            "### Entry Points\n",
            "**main** (Function) in `shop/cart.py`",
            "Decorators: @click.command()",
            "```python\ndef main(): ...\n```",
            "",
            "### Key Functions\n",
            "**price_of** (Function) in `shop/cart.py`",
            "Parameters: product",
            "Docstring: The price.",
            "",
            "### Helper Functions (metadata only)\n",
            "- **round_cents** (Function) in `shop/cart.py` -- Round to cents.",
        ]
    )


def test_the_blast_radius_lists_30_and_counts_the_rest():
    text = format_context_for_llm(_context(blast_radius=[_symbol(f"f{i}") for i in range(32)]))
    assert "## Blast Radius (32 affected symbols)" in text
    assert "- f29 (Function)" in text and "- f30 (Function)" not in text
    assert text.endswith("- ...and 2 more")


def test_long_intent_text_is_cut():
    ctx = _context(
        commit_messages=[{"sha": "abc", "subject": "s", "body": "b" * 250}],
        pr_description="d" * 3100,
        pr_comments=[f"c{i}" for i in range(12)],
    )
    text = format_context_for_llm(ctx)
    assert "  " + "b" * 200 + "\n" in text and "b" * 201 not in text
    assert "d" * 3000 in text and "d" * 3001 not in text
    assert "- c9" in text and "- c10" not in text  # the first 10 comments


def test_intent_search_results_land_above_the_developer_intent_heading():
    # A known bug, pinned so a fix is a deliberate change: the results are written before "## Developer Intent",
    # and their own heading after it.
    ctx = _context(intent_results=[{"content": "cart totals"}, {"fields": {"content": "discount rules"}}, "not a dict"])
    assert format_context_for_llm(ctx).endswith("- cart totals\n- discount rules\n\n## Developer Intent\n\n\n### Intent Search Results\n")


# -- render_markdown ----------------------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    class Today(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 12, 16, tzinfo=UTC)

    monkeypatch.setattr(prompts, "datetime", Today)


def test_a_full_result_renders_front_matter_and_every_section_it_has():
    ctx = _context(changed_files=["shop/cart.py"], changed_symbols=[_symbol("price_of")], communities=["cart", "pricing", "cart"])
    result = {
        "feature_name": "Discounted Prices!",
        "summary": "Prices can be discounted.",
        "capabilities": ["percent discounts"],
        "architecture": "A rule per product.",
        "design_decisions": [],
        "limitations": ["no stacking"],
        "key_files": [{"path": "shop/cart.py", "purpose": "Prices.", "functions": ["price_of"]}, {"path": "x.py"}],
    }
    assert render_markdown(result, ctx) == "\n".join(
        [
            "---",
            'title: "Discounted Prices!"',
            "date: 2026-12-16",
            'scope: "PR #7: discounted prices"',
            "scope_type: pr",
            "slug: discounted-prices",
            "tags:",
            "  - cart",
            "  - pricing",
            "changed_files:",
            "  - shop/cart.py",
            "key_symbols:",
            "  - price_of",
            "---",
            "",
            "# Discounted Prices!",
            "",
            "Prices can be discounted.",
            "",
            "## Capabilities",
            "",
            "- percent discounts",
            "",
            "## Architecture",
            "",
            "A rule per product.",
            "",
            "## Limitations",
            "",
            "- no stacking",
            "",
            "## Key Files",
            "",
            "### `shop/cart.py`",
            "",
            "Prices.",
            "",
            "Functions: `price_of`",
            "",
            "### `x.py`",
            "",
        ]
    )


def test_a_small_result_has_key_decisions_and_ignores_the_full_schemas_sections():
    result = {"feature_name": "Cart", "summary": "S.", "key_decisions": ["keep it small"], "limitations": ["ignored"]}
    page = render_markdown(result, _context(scope_description="Recent changes (last 5 commits)"))
    assert "scope_type: recent" in page
    assert "tags: []\nchanged_files: []\nkey_symbols: []\n" in page
    assert page.endswith("# Cart\n\nS.\n\n## Key Decisions\n\n- keep it small\n")


@pytest.mark.parametrize(
    ("name", "slug"), [("Cart & Checkout", "cart--checkout"), ("  Ünï 2 ", "n-2"), ("!!!", "feature"), ("", "feature")]
)
def test_the_slug_keeps_lowercase_letters_digits_and_dashes(name, slug):
    page = render_markdown({"feature_name": name}, _context(scope_description="abc..def"))
    assert f"\nslug: {slug}\n" in page
    assert "scope_type: range" in page
