"""How Notion enrichment links PRs to their design docs, on a scripted Notion.

The Notion SDK is faked where the enricher imports it (``require``). Searches answer from a table by query text (after
failing a set number of times with the SDK's API error, if asked), pages and their blocks from tables by page id; every
call is recorded with what it was given. Tiers: a page found by the Linear issue's title ("high"), else by the PR's title
("medium"). The links here carry those titles; the Linear enricher saves only the issue id today, which the no-title test
pins.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from types import MappingProxyType, SimpleNamespace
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
    """Search answers by query (pages, or an exception to raise each time), pages by id, blocks by page id; ``flaky``
    makes a query fail with the API error that many times first."""

    search: Mapping[str, Sequence[dict[str, Any]] | Exception] = field(default_factory=dict)
    pages: Mapping[str, dict[str, Any]] = field(default_factory=dict)
    blocks: Mapping[str, Sequence[dict[str, Any] | Exception]] = field(default_factory=dict)
    flaky: dict[str, int] = field(default_factory=dict)
    asked: list[tuple[Any, ...]] = field(default_factory=list)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        notion = self

        class Client:
            def __init__(self, auth: str) -> None:
                notion.asked.append(("client", auth))
                self.pages = SimpleNamespace(retrieve=notion.retrieve)
                self.blocks = SimpleNamespace(children=SimpleNamespace(list=notion.list_children))

            def search(self, query: str, filter: dict[str, Any], sort: dict[str, Any]) -> dict[str, Any]:
                notion.asked.append(("search", query, filter, sort))
                if notion.flaky.get(query, 0) > 0:
                    notion.flaky[query] -= 1
                    raise APIResponseError("rate limited")
                answer = notion.search.get(query, [])
                if isinstance(answer, Exception):
                    raise answer
                return {"results": list(answer)}

        def iterate(list_children: Any, block_id: str) -> Any:
            notion.asked.append(("blocks", list_children == notion.list_children, block_id))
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

    def list_children(self, **_kwargs: Any) -> None:
        raise AssertionError("read through iterate_paginated_api only")

    def searches(self) -> list[str]:
        return [ask[1] for ask in self.asked if ask[0] == "search"]


@dataclass
class Store:
    """Records each upsert; answers with ``upserted_count`` when set, else the number of records."""

    upserted_count: int | None = None
    batches: list[list[IntentRecord]] = field(default_factory=list)

    def upsert_batch(self, records: list[IntentRecord]) -> int:
        self.batches.append(list(records))
        return len(records) if self.upserted_count is None else self.upserted_count


@dataclass
class Run:
    result: EnrichmentResult
    store: Store
    links: Mapping[str, Mapping[str, str]]

    @property
    def records(self) -> list[IntentRecord]:
        return [record for batch in self.store.batches for record in batch]


def enrich(
    monkeypatch: pytest.MonkeyPatch,
    notion: Notion,
    links: Mapping[str, Any],
    *,
    full: bool = False,
    store: Store | None = None,
) -> Run:
    notion.install(monkeypatch)
    state = EnrichmentState(enrichment_links=links)  # pyright: ignore[reportArgumentType] - some tests pass odd links
    store = store or Store()
    result = notion_enricher.enrich_with_notion_docs(
        store,  # pyright: ignore[reportArgumentType] - records upserts in place of Pinecone
        "secret",
        state,
        full_enrichment=full,
    )
    return Run(result, store, state.enrichment_links)


LINKED = {"linear_issue_id": "ENG-7", "linear_issue_title": "Checkout totals", "pr_title": "Fix cart", "commit_sha": "abc"}
DOC_BLOCKS = [block("heading_1", "Goals"), block("paragraph", "Totals match the receipt.")]


def documented(search: Mapping[str, Sequence[dict[str, Any]] | Exception] | None = None, **options: Any) -> Notion:
    """doc-1 exists: its page is titled "Checkout design", and its blocks give it content."""
    options.setdefault("blocks", {"doc-1": DOC_BLOCKS})
    return Notion(search=search or {}, pages={"doc-1": page("doc-1", "Checkout design")}, **options)


def test_a_page_found_by_the_linear_issues_title_links_with_high_confidence_and_becomes_a_record(monkeypatch):
    notion = documented({"Checkout totals": [page("doc-1", "Checkout spec"), page("doc-9")]})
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
            raw_text=f"Checkout spec {content}",  # the search hit's title, then the content
            match_confidence="high",
            linear_issue_id="ENG-7",
            notion_page_id="doc-1",
        )
    ]


def test_the_client_uses_the_token_and_searches_pages_most_recently_edited_first(monkeypatch):
    notion = documented()
    enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert notion.asked[0] == ("client", "secret")
    assert notion.asked[1] == (
        "search",
        "Checkout totals",
        {"property": "object", "value": "page"},
        {"direction": "descending", "timestamp": "last_edited_time"},
    )


def test_a_pages_blocks_are_read_through_the_clients_block_list(monkeypatch):
    notion = documented({"Checkout totals": [page("doc-1")]})
    enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert ("blocks", True, "doc-1") in notion.asked


def test_a_linked_page_is_saved_in_the_link(monkeypatch):
    run = enrich(monkeypatch, documented({"Checkout totals": [page("doc-1")]}), {"12": dict(LINKED)})

    assert run.links["12"]["notion_page_id"] == "doc-1"


def test_without_a_linear_match_the_prs_own_title_links_with_medium_confidence(monkeypatch):
    notion = documented({"Fix cart": [page("doc-1")]})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert notion.searches() == ["Checkout totals", "Fix cart"]
    assert [r.match_confidence for r in run.records] == ["medium"]


def test_the_linear_title_is_searched_only_for_a_pr_with_a_linear_issue(monkeypatch):
    notion = documented()
    enrich(monkeypatch, notion, {"12": {"linear_issue_title": "Checkout totals", "pr_title": "Fix cart"}})

    assert notion.searches() == ["Fix cart"]


def test_a_link_with_no_title_to_search_is_a_no_match(monkeypatch, caplog):
    notion = documented()
    with caplog.at_level(logging.DEBUG, logger=notion_enricher.__name__):
        run = enrich(monkeypatch, notion, {"12": {"linear_issue_id": "ENG-7"}})

    assert notion.searches() == []
    assert run.result == EnrichmentResult(0, 0, 0, 1, 0)
    assert run.store.batches == []
    assert [r.getMessage() for r in caplog.records] == ["No Notion page found for PR #12: ENG-7"]


def test_an_incremental_run_skips_prs_that_already_have_a_page(monkeypatch):
    notion = documented({"Checkout totals": [page("doc-1")]})
    run = enrich(monkeypatch, notion, {"12": {**LINKED, "notion_page_id": "old"}})

    assert notion.searches() == []
    assert run.result == EnrichmentResult(0, 0, 0, 0, 0)


def test_a_full_run_relinks_every_pr(monkeypatch):
    notion = documented({"Checkout totals": [page("doc-1")]})
    links = {"12": {**LINKED, "notion_page_id": "old"}, "13": {"pr_title": "Checkout totals", "notion_page_id": "old"}}
    run = enrich(monkeypatch, notion, links, full=True)

    assert {key: link["notion_page_id"] for key, link in run.links.items()} == {"12": "doc-1", "13": "doc-1"}


def test_a_full_run_that_finds_no_page_keeps_the_page_id_saved_before(monkeypatch):
    run = enrich(monkeypatch, documented(), {"12": {**LINKED, "notion_page_id": "old"}}, full=True)

    assert run.links["12"]["notion_page_id"] == "old"


@pytest.mark.parametrize("found", [page(None), page(""), {}], ids=["no id", "empty id", "empty page"])
def test_a_page_without_an_id_is_an_error_and_leaves_the_link_alone(monkeypatch, found):
    run = enrich(monkeypatch, documented({"Checkout totals": [found]}), {"12": dict(LINKED)})

    assert run.result == EnrichmentResult(0, 0, 0, 0, 1)
    assert "notion_page_id" not in run.links["12"]


def test_a_page_that_yields_no_content_is_an_error(monkeypatch):
    notion = Notion(search={"Checkout totals": [page("doc-2")]}, pages={"doc-2": {"properties": {}}})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert run.result == EnrichmentResult(0, 0, 0, 0, 1)
    assert "notion_page_id" not in run.links["12"]


def test_a_failing_pr_is_counted_as_an_error_and_the_batch_goes_on(monkeypatch, caplog):
    notion = documented({"Checkout totals": RuntimeError("socket closed"), "Fix totals": [page("doc-1")]})
    links = {"12": dict(LINKED), "13": {"pr_title": "Fix totals"}}
    with caplog.at_level(logging.WARNING, logger=notion_enricher.__name__):
        run = enrich(monkeypatch, notion, links)

    assert run.result == EnrichmentResult(1, 0, 1, 0, 1)
    assert [(r.getMessage(), r.exc_info is not None) for r in caplog.records] == [("Error processing PR #12 for Notion enrichment", True)]


def test_a_page_id_that_cannot_be_saved_still_upserts_its_record_and_counts_as_an_error(monkeypatch):
    read_only_link = MappingProxyType(dict(LINKED))
    run = enrich(monkeypatch, documented({"Checkout totals": [page("doc-1")]}), {"12": read_only_link})

    assert run.result == EnrichmentResult(records_upserted=1, high_confidence=0, medium_confidence=0, no_match=0, errors=1)


@pytest.mark.parametrize("full", [False, True], ids=["incremental", "full"])
def test_a_link_that_is_not_an_object_stops_the_run(monkeypatch, full):
    with pytest.raises(AttributeError):
        enrich(monkeypatch, documented(), {"12": "ENG-7"}, full=full)


def test_a_notion_api_error_is_retried(monkeypatch):
    notion = documented({"Checkout totals": [page("doc-1")]}, flaky={"Checkout totals": 2})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert notion.searches() == ["Checkout totals"] * 3
    assert run.result.high_confidence == 1


def test_a_search_that_keeps_failing_is_given_up_after_three_tries(monkeypatch):
    notion = documented(flaky={"Checkout totals": 5})
    run = enrich(monkeypatch, notion, {"12": {"linear_issue_id": "ENG-7", "linear_issue_title": "Checkout totals"}})

    assert notion.searches() == ["Checkout totals"] * 3
    assert run.result.errors == 1


def test_a_pr_key_that_is_not_a_number_gives_a_record_without_a_pr_number(monkeypatch):
    run = enrich(monkeypatch, documented({"Checkout totals": [page("doc-1")]}), {"pr-12": dict(LINKED)})

    assert [r.pr_number for r in run.records] == [None]


def test_the_result_counts_what_the_store_reports_upserting(monkeypatch):
    notion = documented({"Checkout totals": [page("doc-1")]})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)}, store=Store(upserted_count=0))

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
    notion = documented({"Checkout totals": [page("doc-1")]}, blocks={"doc-1": blocks})
    run = enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert [r.content for r in run.records] == ["Checkout design\n\nIntro\n\n## Goals\n\nFirst\n\n## Why\n\nBecause"]


def test_content_keeps_the_sections_read_before_the_block_list_failed(monkeypatch, caplog):
    blocks = [block("heading_1", "Goals"), block("paragraph", "First"), RuntimeError("cursor expired")]
    notion = documented({"Checkout totals": [page("doc-1")]}, blocks={"doc-1": blocks})
    with caplog.at_level(logging.WARNING, logger=notion_enricher.__name__):
        run = enrich(monkeypatch, notion, {"12": dict(LINKED)})

    assert [r.content for r in run.records] == ["Checkout design\n\n## Goals\n\nFirst"]
    assert [r.getMessage() for r in caplog.records] == ["Failed to extract blocks from Notion page doc-1: cursor expired"]


def test_content_and_raw_text_are_cut_to_the_longest_prefix_within_2048_utf8_bytes(monkeypatch):
    notion = documented({"Checkout totals": [page("doc-1", "T")]}, blocks={"doc-1": [block("heading_1", "Ü" * 2000)]})
    (record,) = enrich(monkeypatch, notion, {"12": dict(LINKED)}).records

    for text in (record.content, record.raw_text):
        assert 2047 <= len(text.encode("utf-8")) <= 2048  # 2-byte characters: the cut lands on 2047 or 2048
    assert record.content.startswith("Checkout design\n\n## ÜÜ")


def test_an_empty_token_is_refused():
    with pytest.raises(ValueError, match="Notion integration token is required"):
        notion_enricher.enrich_with_notion_docs(Store(), "", EnrichmentState())  # pyright: ignore[reportArgumentType]


def test_a_state_without_links_returns_zeros(monkeypatch):
    run = enrich(monkeypatch, documented(), {})

    assert run.result == EnrichmentResult(0, 0, 0, 0, 0)
