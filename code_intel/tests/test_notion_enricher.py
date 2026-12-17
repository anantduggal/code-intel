"""How Notion enrichment links PRs to their design docs, on a scripted Notion.

The Notion SDK is faked where the enricher imports it (``require``): searches answer from a table by query text, pages
and their blocks from tables by page id, and every call is recorded. The links are an EnrichmentState's, as the Linear
enricher leaves them. Tiers: a page found by the Linear issue's title ("high"), else by the PR's title ("medium").
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from code_intel.intent import notion_enricher
from code_intel.intent.models import SOURCE_TYPE_NOTION, EnrichmentResult, EnrichmentState, IntentRecord


class APIResponseError(Exception):
    pass


@pytest.fixture(autouse=True)
def fresh_retry_wrappers():
    """The retry wrappers are cached per function and close over the SDK's error class, so build them afresh around
    each test: the fake SDK's class must not leak into another test."""
    notion_enricher._with_retry.cache_clear()
    yield
    notion_enricher._with_retry.cache_clear()


def page(page_id: str | None, title: str = "Design doc") -> dict[str, Any]:
    found: dict[str, Any] = {"properties": {"Name": {"type": "title", "title": [{"plain_text": title}]}}}
    if page_id is not None:
        found["id"] = page_id
    return found


def block(kind: str, text: str) -> dict[str, Any]:
    return {"type": kind, kind: {"rich_text": [{"plain_text": text}]}}


@dataclass
class Notion:
    """Search answers by query (a page list, or an exception to raise each time), pages by id, blocks by page id."""

    search: Mapping[str, Sequence[dict[str, Any]] | Exception] = field(default_factory=dict)
    pages: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    blocks: Mapping[str, Sequence[dict[str, Any] | Exception]] = field(default_factory=dict)
    asked: list[tuple[str, str]] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        notion = self

        class Client:
            def __init__(self, auth: str) -> None:
                self.pages = SimpleNamespace(retrieve=notion.retrieve)
                self.blocks = SimpleNamespace(children=SimpleNamespace(list=None))

            def search(self, query: str, **_options: Any) -> dict[str, Any]:
                notion.asked.append(("search", query))
                answer = notion.search.get(query, [])
                if isinstance(answer, Exception):
                    raise answer
                return {"results": answer}

        def iterate(_list: Any, block_id: str) -> Any:
            for item in self.blocks.get(block_id, []):
                if isinstance(item, Exception):
                    raise item
                yield item

        sdk = {
            "notion_client": SimpleNamespace(Client=Client),
            "notion_client.errors": SimpleNamespace(APIResponseError=APIResponseError),
            "notion_client.helpers": SimpleNamespace(iterate_paginated_api=iterate),
        }
        monkeypatch.setattr(notion_enricher, "require", lambda _extra, name: sdk[name])
        monkeypatch.setattr("time.sleep", lambda _seconds: None)  # backoff's waits

    def retrieve(self, page_id: str) -> dict[str, Any]:
        self.asked.append(("retrieve", page_id))
        return self.pages[page_id]


@dataclass
class Store:
    reports: int | None = None
    batches: list[list[IntentRecord]] = field(default_factory=list)

    def upsert_batch(self, records: list[IntentRecord]) -> int:
        self.batches.append(list(records))
        return len(records) if self.reports is None else self.reports


@dataclass
class Run:
    result: EnrichmentResult
    store: Store
    links: dict[str, dict[str, str]]

    @property
    def records(self) -> list[IntentRecord]:
        return [record for batch in self.store.batches for record in batch]


def enrich(
    monkeypatch: pytest.MonkeyPatch,
    notion: Notion,
    links: dict[str, dict[str, str]],
    *,
    full: bool = False,
    store: Store | None = None,
) -> Run:
    notion.install(monkeypatch)
    state = EnrichmentState(enrichment_links=links)
    store = store or Store()
    result = notion_enricher.enrich_with_notion_docs(
        store,  # pyright: ignore[reportArgumentType] - records upserts in place of Pinecone
        "secret",
        state,
        full_enrichment=full,
    )
    return Run(result, store, state.enrichment_links)


LINKED = {"linear_issue_id": "ENG-7", "linear_issue_title": "Checkout totals", "pr_title": "Fix cart", "commit_sha": "abc"}
DOC = {"doc-1": page("doc-1", "Checkout design")}
DOC_BLOCKS = {"doc-1": [block("heading_1", "Goals"), block("paragraph", "Totals match the receipt.")]}


def documented(**search: list[dict[str, Any]] | Exception) -> Notion:
    return Notion(search=dict(search), pages=dict(DOC), blocks=dict(DOC_BLOCKS))


def test_a_page_found_by_the_linear_issues_title_links_with_high_confidence(monkeypatch):
    notion = documented(**{"Checkout totals": [page("doc-1", "Checkout design")]})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)})

    content = "Checkout design\n\n## Goals\n\nTotals match the receipt."
    assert run.result == EnrichmentResult(records_upserted=1, high_confidence=1, medium_confidence=0, no_match=0, errors=0)
    assert run.records == [
        IntentRecord(
            _id="notion:" + hashlib.sha256(b"doc-1").hexdigest()[:16],
            content=content,
            source_type=SOURCE_TYPE_NOTION,
            commit_sha="abc",
            pr_number=12,
            author="",
            date="",
            file_paths=[],
            symbol_ids=[],
            annotation_type="",
            raw_text=f"Checkout design {content}",
            match_confidence="high",
            linear_issue_id="ENG-7",
            notion_page_id="doc-1",
        )
    ]


def test_a_linked_page_is_saved_in_the_link(monkeypatch):
    run = enrich(monkeypatch, documented(**{"Checkout totals": [page("doc-1")]}), {"12": dict(LINKED)})

    assert run.links["12"]["notion_page_id"] == "doc-1"


def test_without_a_linear_match_the_prs_own_title_links_with_medium_confidence(monkeypatch):
    notion = documented(**{"Fix cart": [page("doc-1")]})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert [q for kind, q in notion.asked if kind == "search"] == ["Checkout totals", "Fix cart"]
    assert [r.match_confidence for r in run.records] == ["medium"]


def test_the_linear_title_is_searched_only_for_a_pr_with_a_linear_issue(monkeypatch):
    notion = documented()
    enrich(monkeypatch, notion, {"12": {"linear_issue_title": "Checkout totals", "pr_title": "Fix cart"}})

    assert [q for kind, q in notion.asked if kind == "search"] == ["Fix cart"]


def test_a_link_with_no_title_to_search_is_a_no_match(monkeypatch):
    notion = documented()
    run = enrich(monkeypatch, notion, {"12": {"linear_issue_id": "ENG-7"}})

    assert notion.asked == []
    assert run.result == EnrichmentResult(0, 0, 0, 1, 0)
    assert run.store.batches == []


def test_an_incremental_run_skips_prs_that_already_have_a_page(monkeypatch):
    notion = documented(**{"Checkout totals": [page("doc-1")]})
    run = enrich(monkeypatch, notion, {"12": {**LINKED, "notion_page_id": "old"}})

    assert notion.asked == []
    assert run.result == EnrichmentResult(0, 0, 0, 0, 0)


def test_a_full_run_relinks_every_pr(monkeypatch):
    run = enrich(monkeypatch, documented(**{"Checkout totals": [page("doc-1")]}), {"12": {**LINKED, "notion_page_id": "old"}}, full=True)

    assert run.links["12"]["notion_page_id"] == "doc-1"


@pytest.mark.parametrize("found", [page(None), page("")], ids=["no id", "empty id"])
def test_a_page_without_an_id_is_an_error_and_leaves_the_link_alone(monkeypatch, found):
    run = enrich(monkeypatch, documented(**{"Checkout totals": [found]}), {"12": dict(LINKED)})

    assert run.result == EnrichmentResult(0, 0, 0, 0, 1)
    assert "notion_page_id" not in run.links["12"]


def test_a_page_that_yields_no_content_is_an_error(monkeypatch):
    notion = Notion(search={"Checkout totals": [page("doc-2")]}, pages={"doc-2": {"properties": {}}})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert run.result == EnrichmentResult(0, 0, 0, 0, 1)
    assert "notion_page_id" not in run.links["12"]


def test_a_failing_pr_is_counted_as_an_error_and_the_batch_goes_on(monkeypatch, caplog):
    notion = documented(**{"Checkout totals": RuntimeError("socket closed"), "Fix totals": [page("doc-1")]})
    links = {"12": dict(LINKED), "13": {"pr_title": "Fix totals"}}
    with caplog.at_level(logging.WARNING, logger=notion_enricher.__name__):
        run = enrich(monkeypatch, notion, links)

    assert run.result == EnrichmentResult(1, 0, 1, 0, 1)
    assert [(r.getMessage(), r.exc_info is not None) for r in caplog.records] == [("Error processing PR #12 for Notion enrichment", True)]


def test_a_notion_api_error_is_retried(monkeypatch):
    calls = {"n": 0}
    notion = documented()
    notion.install(monkeypatch)

    def flaky(_client: Any, query: str) -> list[dict[str, Any]]:
        calls["n"] += 1
        if calls["n"] < 3:
            raise APIResponseError("rate limited")
        return [page("doc-1")]

    monkeypatch.setattr(notion_enricher, "_notion_search_once", flaky)
    state = EnrichmentState(enrichment_links={"12": dict(LINKED)})
    result = notion_enricher.enrich_with_notion_docs(Store(), "secret", state)  # pyright: ignore[reportArgumentType]

    assert calls["n"] == 3
    assert result.high_confidence == 1


def test_a_pr_key_that_is_not_a_number_gives_a_record_without_a_pr_number(monkeypatch):
    run = enrich(monkeypatch, documented(**{"Checkout totals": [page("doc-1")]}), {"pr-12": dict(LINKED)})

    assert [r.pr_number for r in run.records] == [None]


def test_the_result_counts_what_the_store_reports_upserting(monkeypatch):
    notion = documented(**{"Checkout totals": [page("doc-1")]})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)}, store=Store(reports=0))

    assert len(run.records) == 1 and run.result.records_upserted == 0


def test_content_is_the_title_each_heading_and_the_first_paragraph_under_it(monkeypatch):
    blocks = [
        block("paragraph", "Intro"),
        block("heading_2", "Goals"),
        block("paragraph", "  "),
        block("paragraph", "First"),
        block("paragraph", "Second"),
        block("bulleted_list_item", "A bullet"),
        block("heading_3", "Why"),
        block("paragraph", "Because"),
    ]
    notion = Notion(search={"Checkout totals": [page("doc-1")]}, pages=dict(DOC), blocks={"doc-1": blocks})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert [r.content for r in run.records] == ["Checkout design\n\nIntro\n\n## Goals\n\nFirst\n\n## Why\n\nBecause"]


def test_content_keeps_the_sections_read_before_the_block_list_failed(monkeypatch):
    blocks = [block("heading_1", "Goals"), block("paragraph", "First"), RuntimeError("cursor expired")]
    notion = Notion(search={"Checkout totals": [page("doc-1")]}, pages=dict(DOC), blocks={"doc-1": blocks})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert [r.content for r in run.records] == ["Checkout design\n\n## Goals\n\nFirst"]


def test_content_and_raw_text_are_cut_to_2048_utf8_bytes_without_splitting_a_character(monkeypatch):
    blocks = [block("heading_1", "Ü" * 2000)]
    notion = Notion(search={"Checkout totals": [page("doc-1", "T")]}, pages={"doc-1": page("doc-1", "T")}, blocks={"doc-1": blocks})
    (record,) = enrich(monkeypatch, notion, {"12": dict(LINKED)}).records

    for text in (record.content, record.raw_text):
        assert len(text.encode("utf-8")) <= 2048 and len(text.encode("utf-8")) >= 2047
    assert record.content.startswith("T\n\n## ÜÜ")


def test_an_empty_token_is_refused():
    with pytest.raises(ValueError, match="Notion integration token is required"):
        notion_enricher.enrich_with_notion_docs(Store(), "", EnrichmentState())  # pyright: ignore[reportArgumentType]


def test_a_state_without_links_returns_zeros(monkeypatch):
    run = enrich(monkeypatch, documented(), {})

    assert run.result == EnrichmentResult(0, 0, 0, 0, 0)
