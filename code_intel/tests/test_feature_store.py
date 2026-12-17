"""How a synthesized feature doc is saved and read back: its front matter, its Pinecone records, and what
``write_feature_doc`` writes where. Pinecone is replaced by a recording fake; the JSON index is the real one."""

from __future__ import annotations

import dataclasses
import logging
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from code_intel.synthesis.assembler import AssembledContext
from code_intel.synthesis.frontmatter import parse_frontmatter
from code_intel.synthesis.index import FeatureIndex
from code_intel.synthesis.prompts import render_markdown
from code_intel.synthesis.store import MAX_CHANGED_FILES, MAX_TAGS, _chunk_markdown_sections, write_feature_doc
from code_intel.synthesis.synthesizer import SynthesisResult

# -- reading front matter back --------------------------------------------------------------------------------------


def test_front_matter_holds_values_and_lists_without_their_quotes() -> None:
    doc = "---\ntitle: \"Cart\"\nslug: cart\ntags:\n  - 'auth'\n  - billing\nempty: []\n---\n\n# Cart\nBody\n"
    assert parse_frontmatter(doc) == (
        {"title": "Cart", "slug": "cart", "tags": ["auth", "billing"], "empty": "[]"},
        "# Cart\nBody\n",
    )


@pytest.mark.parametrize("doc", ["# Cart\n---\nx: y\n---\n", "---\ntitle: Cart\n", "", " ---\nx: y\n---\n"])
def test_a_doc_without_front_matter_is_all_body(doc: str) -> None:
    assert parse_frontmatter(doc) == ({}, doc)


def test_a_list_ends_at_the_first_line_that_is_not_an_item_and_blank_lines_are_skipped() -> None:
    doc = "---\ntags:\n  - a\n\n  - b\n-\n  - c\nnote: x: y\nno colon here\nlast:\n---\n"
    assert parse_frontmatter(doc)[0] == {"tags": ["a", "b"], "note": "x: y", "last": []}


def test_a_later_key_replaces_an_earlier_one_in_place() -> None:
    assert list(parse_frontmatter("---\na: 1\nb: 2\na:\n- x\n---\n")[0].items()) == [("a", ["x"]), ("b", "2")]


# -- Pinecone records -----------------------------------------------------------------------------------------------


def test_each_section_with_text_is_a_record_carrying_the_docs_metadata() -> None:
    body = "Intro line\n\n## Design Decisions\n- one\n## Empty\n\n## Limits & Risks\nsome\n"
    fm = {"title": "Cart", "date": "2026-12-01", "scope_type": "pr", "tags": ["auth"], "changed_files": ["a.py"]}
    records = _chunk_markdown_sections("cart", body, fm)
    assert [(r["_id"], r["section"], r["content"]) for r in records] == [
        ("feature:cart:introduction", "Introduction", "Introduction\n\nIntro line"),
        ("feature:cart:design-decisions", "Design Decisions", "Design Decisions\n\n- one"),
        ("feature:cart:limits--risks", "Limits & Risks", "Limits & Risks\n\nsome"),
    ]
    assert {k: v for k, v in records[0].items() if k not in ("_id", "section", "content")} == {
        "feature_slug": "cart", "feature_name": "Cart", "date": "2026-12-01", "scope_type": "pr",
        "tags": ["auth"], "changed_files": ["a.py"],
    }  # fmt: skip


def test_sections_whose_headings_slugify_alike_get_ids_of_their_own() -> None:
    """Pinecone keeps one record per id, so a repeated id would replace a section with the next."""
    body = "intro\n## Introduction\nmore\n## A&B\nx\n## AB\ny\n## AB 2\nz\n## AB\nw"
    ids = [r["_id"] for r in _chunk_markdown_sections("cart", body, {})]
    assert ids == [
        "feature:cart:introduction",
        "feature:cart:introduction-2",
        "feature:cart:ab",
        "feature:cart:ab-2",
        "feature:cart:ab-2-2",  # "AB 2" is itself ab-2, which the second AB took
        "feature:cart:ab-3",
    ]


def test_a_heading_with_no_safe_characters_gets_the_id_section() -> None:
    (record,) = _chunk_markdown_sections("cart", "## !!!\ntext", {})
    assert (record["_id"], record["section"], record["feature_name"]) == ("feature:cart:section", "!!!", "")


def test_tags_and_changed_files_are_capped_and_a_value_that_is_not_a_list_counts_as_none() -> None:
    fm = {"tags": [f"t{i}" for i in range(30)], "changed_files": [f"f{i}" for i in range(99)]}
    (record,) = _chunk_markdown_sections("cart", "text", fm)
    assert record["tags"] == fm["tags"][:MAX_TAGS]
    assert record["changed_files"] == fm["changed_files"][:MAX_CHANGED_FILES]
    (record,) = _chunk_markdown_sections("cart", "text", {"tags": "[]", "changed_files": "a.py"})
    assert (record["tags"], record["changed_files"]) == ([], [])


# -- write_feature_doc ----------------------------------------------------------------------------------------------


class FakePinecone:
    def __init__(self, *, fails: bool = False) -> None:
        self.fails = fails
        self.upserts: list[tuple[str, list[dict[str, object]]]] = []

    def upsert_feature(self, slug: str, sections: list[dict[str, object]]) -> int:
        self.upserts.append((slug, sections))
        if self.fails:
            raise RuntimeError("pinecone is down")
        return len(sections)


def context(**overrides: Any) -> AssembledContext:
    values: dict[str, Any] = {f.name: [] for f in dataclasses.fields(AssembledContext)}
    values.update(scope_description="PR #7", pr_description="")
    values.update(
        changed_files=["shop/cart.py", "shop/pay.py"],
        changed_symbols=[{"name": f"f{i}"} for i in range(12)],
        communities=["cart", "auth", "cart"],
    )
    return AssembledContext(**(values | overrides))


def result(markdown: str, name: str = "Cart & Checkout") -> SynthesisResult:
    return SynthesisResult(feature_name=name, markdown=markdown, schema_used="full", input_tokens=0, output_tokens=0,
                           model="m", was_refined=False)  # fmt: skip


@pytest.fixture
def saved(tmp_path: Path):
    """Save a doc with ``context(**ctx)`` into ``tmp_path/docs``; the JSON index lives in ``tmp_path`` across saves."""

    def save(markdown: str = "---\ntitle: old\n---\n# Cart\n\n## Why\nFaster checkout.\n", pinecone=None, **ctx: Any):
        index = FeatureIndex(tmp_path)
        path = write_feature_doc(result(markdown), context(**ctx), tmp_path / "docs", index, pinecone)
        return path, index

    return save


def today() -> str:
    return datetime.now(tz=UTC).strftime("%Y-%m-%d")


def test_the_doc_is_written_under_its_slug_with_fresh_front_matter(saved) -> None:
    before = today()
    path, _ = saved()
    after = today()
    assert path.name == "cart--checkout.md"
    head, body = path.read_text().split("\n---\n\n", 1)
    lines = head.splitlines()
    assert lines[0] == "---" and lines[2] in (f"date: {before}", f"date: {after}")
    assert [lines[1], *lines[3:6]] == ['title: "Cart & Checkout"', 'scope: "PR #7"', "scope_type: pr", "slug: cart--checkout"]
    assert "title: old" not in head
    assert "tags:\n  - cart\n  - auth\nchanged_files:\n  - shop/cart.py\n  - shop/pay.py\n" in head  # no repeated tag
    assert head.endswith("key_symbols:\n" + "".join(f"  - f{i}\n" for i in range(10)).rstrip("\n"))  # the first 10
    assert body == "# Cart\n\n## Why\nFaster checkout.\n"


def test_the_saved_front_matter_is_the_one_render_markdown_wrote(saved) -> None:
    page = render_markdown({"feature_name": "Cart & Checkout", "summary": "Faster checkout."}, context())
    path, _ = saved(markdown=page)
    undated = re.compile(r"^date: .*$", re.MULTILINE)
    assert undated.sub("date: -", path.read_text()) == undated.sub("date: -", page)


def test_the_index_gets_the_front_matter_and_the_first_line_of_text_as_its_summary(saved, tmp_path: Path) -> None:
    _, index = saved(markdown="\n\n# Cart\n\n  " + "x" * 250 + "  \nmore\n")
    ((slug, entry),) = index.items()
    assert slug == "cart--checkout"
    assert {key: value for key, value in entry.items() if key != "date"} == {
        "title": "Cart & Checkout",
        "scope": "PR #7",
        "scope_type": "pr",
        "tags": ["cart", "auth"],
        "changed_files": ["shop/cart.py", "shop/pay.py"],
        "key_symbols": [f"f{i}" for i in range(10)],
        "summary": "x" * 200,
    }
    assert list(entry) == ["title", "date", "scope", "scope_type", "tags", "changed_files", "key_symbols", "summary"]
    assert (tmp_path / "docs" / "_index.md").exists()


def test_a_doc_links_the_indexed_docs_that_share_its_changed_files_but_not_itself(saved, tmp_path: Path) -> None:
    index = FeatureIndex(tmp_path)
    index.update("payments", {"title": "Payments", "changed_files": ["shop/pay.py"]})
    index.update("search", {"title": "Search", "changed_files": ["shop/search.py"]})
    saved()
    path, _ = saved()  # now the index holds this doc too
    text = path.read_text()
    assert "\n## Related Features\n" in text and "- [[payments]] -- Payments (1 shared files)" in text
    assert "[[search]]" not in text and "[[cart--checkout]]" not in text


def test_the_sections_go_to_pinecone_with_the_docs_metadata(saved, caplog: pytest.LogCaptureFixture) -> None:
    pinecone = FakePinecone()
    with caplog.at_level(logging.INFO, logger="code_intel.synthesis.store"):
        path, _ = saved(pinecone=pinecone)
    ((slug, records),) = pinecone.upserts
    assert slug == "cart--checkout"
    assert [r["section"] for r in records] == ["Introduction", "Why"]
    assert (records[0]["feature_name"], records[0]["scope_type"], records[0]["tags"]) == ("Cart & Checkout", "pr", ["cart", "auth"])
    assert [r.getMessage() for r in caplog.records] == [
        f"Wrote feature doc: {path}",
        "Upserted 2 sections to Pinecone for 'cart--checkout'",
    ]


def test_a_pinecone_failure_is_logged_and_the_doc_is_still_saved(saved, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="code_intel.synthesis.store"):
        path, index = saved(pinecone=FakePinecone(fails=True))
    assert path.exists() and [slug for slug, _ in index.items()] == ["cart--checkout"]
    assert [r.getMessage() for r in caplog.records] == ["Pinecone upsert failed for 'cart--checkout', continuing"]
