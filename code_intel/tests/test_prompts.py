"""The feature-doc prompt and page: what format_context_for_llm tells the model, and how render_markdown writes its answer.

The contexts here are shaped like the assembler's: lists of dicts, and the scope worded "PR #N", "recent changes",
"commits a..b" or "ref X". Intent search results are the dicts this module reads (``content``, or ``fields.content``).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from code_intel.synthesis import prompts
from code_intel.synthesis.assembler import AssembledContext
from code_intel.synthesis.prompts import format_context_for_llm, render_markdown


@pytest.fixture(autouse=True)
def _today(monkeypatch: pytest.MonkeyPatch) -> None:
    """The page's front matter carries today's date: pin it."""

    class Today(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return datetime(2026, 12, 16, tzinfo=UTC)

    monkeypatch.setattr(prompts, "datetime", Today)


def _context(**overrides: Any) -> AssembledContext:
    fields: dict[str, Any] = {
        "scope_description": "PR #7",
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
    assert format_context_for_llm(_context()) == "## Scope\n\nPR #7\nChanged files: 0\nChanged symbols: 0"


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
        entry_points=[_symbol("main", decorators="@click.command()", parameters="ctx", source="def main(): ...")],
        key_functions=[_symbol("price_of", parameters="product", docstring="The price.", source="def price_of(p): ...")],
        helper_metadata=[_symbol("round_cents", docstring="Round to cents.")],
    )
    assert format_context_for_llm(ctx) == "\n".join(
        [
            "## Scope\n\nPR #7",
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
            "Parameters: ctx",
            "```python\ndef main(): ...\n```",
            "",
            "### Key Functions\n",
            "**price_of** (Function) in `shop/cart.py`",
            "Parameters: product",
            "Docstring: The price.",
            "```python\ndef price_of(p): ...\n```",
            "",
            "### Helper Functions (metadata only)\n",
            "- **round_cents** (Function) in `shop/cart.py` -- Round to cents.",
        ]
    )


@pytest.mark.parametrize(("affected", "more"), [(30, None), (31, "- ...and 1 more"), (45, "- ...and 15 more")])
def test_the_blast_radius_lists_30_and_counts_the_rest(affected, more):
    text = format_context_for_llm(_context(blast_radius=[_symbol(f"f{i}") for i in range(affected)]))
    assert f"## Blast Radius ({affected} affected symbols)" in text
    assert "- f29 (Function)" in text and "- f30 (Function)" not in text
    assert (text.splitlines()[-1] == more) if more else "more" not in text


def test_long_text_is_cut_to_its_limit():
    ctx = _context(
        commit_messages=[{"sha": "abc", "subject": "s", "body": "b" * 250}],
        pr_description="d" * 3100,
        pr_comments=["c" * 350] + [f"c{i}" for i in range(1, 12)],
        key_functions=[_symbol("k", docstring="k" * 250)],
        helper_metadata=[_symbol("h", docstring="h" * 150)],
    )
    lines = format_context_for_llm(ctx).split("\n")
    assert "  " + "b" * 200 in lines  # a commit body: 200 characters
    assert "d" * 3000 in lines  # the PR description: 3,000
    assert "- " + "c" * 300 in lines  # a PR comment: 300
    assert "- c9" in lines and "- c10" not in lines  # and only the first 10 comments
    assert "Docstring: " + "k" * 200 in lines  # a key function's docstring: 200
    assert "- **h** (Function) in `shop/cart.py` -- " + "h" * 100 in lines  # a helper's docstring: 100


def test_intent_search_results_land_above_the_developer_intent_heading():
    # A known bug, pinned so a fix is a deliberate change: the results are written before "## Developer Intent",
    # and their own heading after it, with nothing under it.
    results = [
        {"content": "cart totals"},
        {"fields": {"content": "discount rules"}},  # no "content" key: the fields' content
        {"content": "", "fields": {"content": "unused"}},  # an empty "content" is skipped; fields are not read
        "not a dict",
        {"content": "x" * 250},  # cut to 200
    ]
    assert format_context_for_llm(_context(intent_results=results)).endswith(
        "- cart totals\n- discount rules\n- " + "x" * 200 + "\n\n## Developer Intent\n\n\n### Intent Search Results\n"
    )


def test_only_the_first_10_intent_search_results_are_read():
    text = format_context_for_llm(_context(intent_results=[{"content": f"r{i}"} for i in range(12)]))
    assert "- r9\n" in text and "- r10" not in text


# -- render_markdown ----------------------------------------------------------------------------------------------


def test_a_full_result_renders_front_matter_and_every_section_it_has():
    ctx = _context(changed_files=["shop/cart.py"], changed_symbols=[_symbol("price_of")], communities=["cart", "pricing", "cart"])
    result = {
        "feature_name": "Discounted Prices!",
        "summary": "Prices can be discounted.",
        "capabilities": ["percent discounts"],
        "architecture": "A rule per product.",
        "design_decisions": [],
        "limitations": ["no stacking"],
        "dependencies": ["the price table"],
        "integration_points": ["checkout"],
        "key_files": [{"path": "shop/cart.py", "purpose": "Prices.", "functions": ["price_of"]}, {"path": "x.py"}],
    }
    assert render_markdown(result, ctx) == "\n".join(
        [
            "---",
            'title: "Discounted Prices!"',
            "date: 2026-12-16",
            'scope: "PR #7"',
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
            "## Dependencies",
            "",
            "- the price table",
            "",
            "## Integration Points",
            "",
            "- checkout",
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


def test_key_symbols_are_the_first_10_changed_symbols():
    page = render_markdown({}, _context(changed_symbols=[_symbol(f"s{i}") for i in range(12)]))
    assert "  - s9\n---" in page and "s10" not in page


def test_a_small_result_has_key_decisions_and_ignores_the_full_schemas_sections():
    result = {"feature_name": "Cart", "summary": "S.", "key_decisions": ["keep it small"], "limitations": ["ignored"]}
    page = render_markdown(result, _context(scope_description="recent changes"))
    assert "scope_type: recent" in page
    assert "tags: []\nchanged_files: []\nkey_symbols: []\n" in page
    assert page.endswith("# Cart\n\nS.\n\n## Key Decisions\n\n- keep it small\n")


def test_a_capabilities_key_makes_a_full_result_even_when_empty():
    page = render_markdown({"feature_name": "Cart", "capabilities": [], "key_decisions": ["dropped"]}, _context())
    assert "Key Decisions" not in page and "Capabilities" not in page


@pytest.mark.parametrize(
    ("scope", "scope_type"), [("PR #7", "pr"), ("recent changes", "recent"), ("commits a1b2..c3d4", "range"), ("ref v1.0", "range")]
)
def test_the_scope_type_follows_the_assemblers_wording(scope, scope_type):
    assert f"\nscope_type: {scope_type}\n" in render_markdown({}, _context(scope_description=scope))


@pytest.mark.parametrize(
    ("name", "slug"),
    [("Cart & Checkout", "cart--checkout"), ("  Ünï 2 ", "n-2"), ("-Edge-", "edge"), ("a\tb", "ab"), ("!!!", "feature")],
)
def test_the_slug_keeps_lowercase_letters_digits_and_dashes(name, slug):
    assert f"\nslug: {slug}\n" in render_markdown({"feature_name": name}, _context())
