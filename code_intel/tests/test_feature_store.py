"""How a synthesized feature doc is saved and read back: its front matter, its Pinecone records, and what
``write_feature_doc`` writes where. Pinecone is replaced by a recording fake; the JSON index is the real one."""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from typing import Any

import pytest

from code_intel.synthesis.assembler import AssembledContext
from code_intel.synthesis.index import FeatureIndex
from code_intel.synthesis.store import MAX_CHANGED_FILES, MAX_TAGS, _chunk_markdown_sections, _parse_frontmatter, write_feature_doc
from code_intel.synthesis.synthesizer import SynthesisResult

# -- reading front matter back --------------------------------------------------------------------------------------


def test_front_matter_holds_values_and_lists_without_their_quotes() -> None:
    doc = "---\ntitle: \"Cart\"\nslug: cart\ntags:\n  - 'auth'\n  - billing\nempty: []\n---\n\n# Cart\nBody\n"
    assert _parse_frontmatter(doc) == (
        {"title": "Cart", "slug": "cart", "tags": ["auth", "billing"], "empty": "[]"},
        "# Cart\nBody\n",
    )


@pytest.mark.parametrize("doc", ["# Cart\n---\nx: y\n---\n", "---\ntitle: Cart\n", "", " ---\nx: y\n---\n"])
def test_a_doc_without_front_matter_is_all_body(doc: str) -> None:
    assert _parse_frontmatter(doc) == ({}, doc)


def test_a_list_ends_at_the_first_line_that_is_not_an_item_and_blank_lines_are_skipped() -> None:
    doc = "---\ntags:\n  - a\n\n  - b\n-\n  - c\nnote: x: y\nno colon here\nlast:\n---\n"
    assert _parse_frontmatter(doc)[0] == {"tags": ["a", "b"], "note": "x: y", "last": []}


def test_a_later_key_replaces_an_earlier_one_in_place() -> None:
    assert list(_parse_frontmatter("---\na: 1\nb: 2\na:\n- x\n---\n")[0].items()) == [("a", ["x"]), ("b", "2")]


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


def test_a_heading_with_no_safe_characters_gets_the_id_section_and_lists_are_capped() -> None:
    fm = {"tags": [f"t{i}" for i in range(30)], "changed_files": "not a list"}
    (record,) = _chunk_markdown_sections("cart", "## !!!\ntext", fm)
    assert record["_id"] == "feature:cart:section"
    assert (record["tags"], record["changed_files"], record["feature_name"]) == ([f"t{i}" for i in range(MAX_TAGS)], [], "")
    many = _chunk_markdown_sections("c", "x", {"changed_files": [str(i) for i in range(99)]})[0]["changed_files"]
    assert many == [str(i) for i in range(MAX_CHANGED_FILES)]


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
    def save(markdown: str = "---\ntitle: old\n---\n# Cart\n\n## Why\nFaster checkout.\n", pinecone=None, **ctx: Any):
        index = FeatureIndex(tmp_path)
        path = write_feature_doc(result(markdown), context(**ctx), tmp_path / "docs", index, pinecone)
        return path, index

    return save


def test_the_doc_is_written_under_its_slug_with_fresh_front_matter_from_the_context(saved) -> None:
    path, _ = saved()
    assert path.name == "cart--checkout.md"
    text = path.read_text()
    head, body = text.split("\n---\n\n", 1)
    assert "title: old" not in text
    assert head.splitlines()[1:6] == ['title: "Cart & Checkout"', head.splitlines()[2], 'scope: "PR #7"', "scope_type: pr",
                                      "slug: cart--checkout"]  # fmt: skip
    assert "tags:\n  - cart\n  - auth\nchanged_files:" in head  # communities, without repeats
    assert head.endswith("key_symbols:\n  - f0\n  - f1\n  - f2\n  - f3\n  - f4\n  - f5\n  - f6\n  - f7\n  - f8\n  - f9")  # the first 10
    assert body == "# Cart\n\n## Why\nFaster checkout.\n"


def test_the_index_gets_the_front_matter_and_the_first_line_of_text_as_its_summary(saved, tmp_path: Path) -> None:
    _, index = saved(markdown="\n\n# Cart\n\n  " + "x" * 250 + "  \nmore\n")
    ((slug, entry),) = index.items()
    assert slug == "cart--checkout"
    assert list(entry) == ["title", "date", "scope", "scope_type", "tags", "changed_files", "key_symbols", "summary"]
    assert entry["summary"] == "x" * 200
    assert (tmp_path / "docs" / "_index.md").exists()


def test_a_doc_that_shares_files_with_an_indexed_one_links_to_it(saved) -> None:
    saved(markdown="# Pay\nPay text\n", changed_files=["shop/pay.py"])  # same slug: it is replaced below
    first, index = saved(changed_files=["shop/pay.py"])
    assert "## Related Features" not in first.read_text()  # its only neighbour was itself
    index.update("payments", {"title": "Payments", "changed_files": ["shop/pay.py"]})
    path, _ = saved(changed_files=["shop/pay.py"])
    assert "- [[payments]] -- Payments (1 shared files)" in path.read_text()


def test_the_sections_go_to_pinecone_with_the_docs_metadata(saved) -> None:
    pinecone = FakePinecone()
    saved(pinecone=pinecone)
    ((slug, records),) = pinecone.upserts
    assert slug == "cart--checkout"
    assert [r["section"] for r in records] == ["Introduction", "Why"]
    assert (records[0]["feature_name"], records[0]["scope_type"], records[0]["tags"]) == ("Cart & Checkout", "pr", ["cart", "auth"])


def test_a_pinecone_failure_is_logged_and_the_doc_is_still_saved(saved, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="code_intel.synthesis.store"):
        path, index = saved(pinecone=FakePinecone(fails=True))
    assert path.exists() and [slug for slug, _ in index.items()] == ["cart--checkout"]
    assert [r.getMessage() for r in caplog.records] == ["Pinecone upsert failed for 'cart--checkout', continuing"]
