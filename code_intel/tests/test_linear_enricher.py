"""How Linear enrichment links merged PRs to Linear issues, on a scripted world.

``gh`` (PR details, repo URL), the commit-to-PR mapping and Linear's GraphQL API are fakes that answer from tables and
record what they were asked; the store records what it was given; the state file is real. Tiers, most trusted first:
an attachment on the issue naming the PR's URL, an issue id in the PR's text, one at the start of its branch name (all
"high"), then a search by the PR's title and body ("medium").
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from code_intel.intent import linear_enricher
from code_intel.intent.models import SOURCE_TYPE_LINEAR, EnrichmentResult, EnrichmentState, IntentRecord

REPO_URL = "https://github.com/acme/app"
ATTACHMENTS, ISSUE, SEARCH = "attachments", "issue", "search"


def pr(
    title: str = "Add a thing",
    body: str = "",
    branch: str = "main",
    comments: tuple[str, ...] = (),
    merge: str | None = "m1",
) -> dict[str, Any]:
    """``gh pr view --json body,comments,title,mergeCommit,headRefName`` output."""
    return {
        "title": title,
        "body": body,
        "headRefName": branch,
        "comments": [{"author": {"login": "x"}, "body": text} for text in comments],
        "mergeCommit": {"oid": merge} if merge else None,
    }


def issue(identifier: str, title: str = "Issue title", description: str | None = "Issue text", *comments: str) -> dict[str, Any]:
    return {
        "id": f"uuid-{identifier}",
        "identifier": identifier,
        "title": title,
        "description": description,
        "comments": {"nodes": [{"body": text} for text in comments]},
    }


@dataclass
class Linear:
    """Answers the three GraphQL queries from tables (PR URL, identifier or search text -> issue); ``fail`` names
    the query kinds that answer with GraphQL errors. Records each query and the API key it was sent with."""

    attachments: dict[str, dict[str, Any]] = field(default_factory=dict)
    issues: dict[str, dict[str, Any]] = field(default_factory=dict)
    search: dict[str, dict[str, Any]] = field(default_factory=dict)
    fail: tuple[str, ...] = ()
    asked: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    keys: list[str | None] = field(default_factory=list)

    def query(self, client: Any, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        kind = {
            linear_enricher._ATTACHMENTS_QUERY: ATTACHMENTS,
            linear_enricher._ISSUE_BY_IDENTIFIER_QUERY: ISSUE,
            linear_enricher._ISSUE_SEARCH_QUERY: SEARCH,
        }[query]
        self.asked.append((kind, variables))
        self.keys.append(client.headers.get("Authorization"))
        if kind in self.fail:
            raise ValueError("GraphQL errors: [{'message': 'rate limited'}]")
        if kind == ATTACHMENTS:
            found = self.attachments.get(variables["url"])
            return {"attachments": {"nodes": [{"id": "att", "url": variables["url"], "issue": found}] if found else []}}
        if kind == ISSUE:
            found = self.issues.get(variables["identifier"])
            return {"issues": {"nodes": [found] if found else []}}
        found = self.search.get(variables["query"])
        return {"issueSearch": {"nodes": [found] if found else []}}


@dataclass
class Store:
    """Records each upsert; answers with ``reports`` as the count upserted, or else the number of records."""

    reports: int | None = None
    batches: list[list[IntentRecord]] = field(default_factory=list)

    def upsert_batch(self, records: list[IntentRecord]) -> int:
        self.batches.append(list(records))
        return len(records) if self.reports is None else self.reports


@dataclass
class Run:
    result: EnrichmentResult
    store: Store
    state: EnrichmentState
    fetched: list[int]
    mapped_with: list[int]
    linear: Linear

    @property
    def records(self) -> list[IntentRecord]:
        return [record for batch in self.store.batches for record in batch]


def enrich(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    prs: dict[int, Any],
    *,
    mapping: dict[str, int] | None = None,
    linear: Linear | None = None,
    store: Store | None = None,
    saved: EnrichmentState | str | None = None,
    full: bool = False,
    default_output_dir: bool = False,
) -> Run:
    """Run the enricher over ``prs`` (PR number -> ``gh`` details, or None when ``gh`` fails).

    ``mapping`` defaults to one commit per PR; ``saved`` is the state found on disk (raw JSON when a string).
    """
    linear = linear or Linear()
    store = store or Store()
    commits = mapping if mapping is not None else {f"c{n}": n for n in prs}
    fetched: list[int] = []
    mapped_with: list[int] = []

    def build_mapping(_repo: Path, max_prs: int) -> dict[str, int]:
        mapped_with.append(max_prs)
        return dict(commits)

    def fetch(_repo: Path, number: int) -> Any:
        fetched.append(number)
        return prs[number]

    monkeypatch.setattr(linear_enricher, "pr_numbers_by_merge_commit", build_mapping)
    monkeypatch.setattr(linear_enricher, "_fetch_pr_details_for_enrichment", fetch)
    monkeypatch.setattr(linear_enricher, "_get_repo_url", lambda _repo: REPO_URL)
    monkeypatch.setattr(linear_enricher, "_linear_query", linear.query)
    out = tmp_path / (".code-intel" if default_output_dir else "out")
    if isinstance(saved, EnrichmentState):
        saved.save(out)
    elif saved is not None:
        out.mkdir(parents=True)
        (out / ".enrichment_state.json").write_text(saved)
    options: dict[str, Any] = {} if default_output_dir else {"output_dir": out}
    result = linear_enricher.enrich_with_linear_issues(
        tmp_path,
        store,  # pyright: ignore[reportArgumentType] - records upserts in place of Pinecone
        "lin_key",
        full_enrichment=full,
        **options,
    )
    return Run(result, store, EnrichmentState.load(out), fetched, mapped_with, linear)


def test_an_attachment_naming_the_pr_links_its_issue_with_high_confidence(monkeypatch, tmp_path):
    linked = issue("ENG-7", "Fix login", "It loops", "Repro attached", "  ")
    run = enrich(monkeypatch, tmp_path, {7: pr(merge="m7")}, linear=Linear(attachments={f"{REPO_URL}/pull/7": linked}))

    assert run.result == EnrichmentResult(records_upserted=1, high_confidence=1, medium_confidence=0, no_match=0, errors=0)
    assert run.records == [
        IntentRecord(
            _id="linear:ENG-7",
            content="Fix login\n\nIt loops\n\nRepro attached",
            source_type=SOURCE_TYPE_LINEAR,
            commit_sha="m7",
            pr_number=7,
            author="",
            date="",
            file_paths=[],
            symbol_ids=[],
            annotation_type="",
            raw_text="Fix login It loops",
            match_confidence="high",
            linear_issue_id="ENG-7",
        )
    ]
    assert run.linear.asked == [(ATTACHMENTS, {"url": f"{REPO_URL}/pull/7"})]


def test_a_linked_pr_is_saved_for_the_backfill_beside_earlier_links(monkeypatch, tmp_path):
    earlier = EnrichmentState(last_pr_number=3, enrichment_links={"3": {"linear_issue_id": "ENG-3", "notion_page_id": "p"}})
    linear = Linear(attachments={f"{REPO_URL}/pull/7": issue("ENG-7")})
    run = enrich(monkeypatch, tmp_path, {7: pr(), 8: pr()}, linear=linear, saved=earlier)

    assert run.state.enrichment_links == {
        "3": {"linear_issue_id": "ENG-3", "notion_page_id": "p"},
        "7": {"linear_issue_id": "ENG-7"},
    }
    assert run.state.last_pr_number == 8


def test_every_linear_request_carries_the_api_key(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {1: pr(body="ENG-1")})

    assert run.linear.keys and set(run.linear.keys) == {"lin_key"}


def test_an_attachment_whose_issue_has_no_id_is_not_a_link(monkeypatch, tmp_path):
    linear = Linear(attachments={f"{REPO_URL}/pull/2": {"title": "an issue without an identifier"}})
    run = enrich(monkeypatch, tmp_path, {2: pr()}, linear=linear)

    assert run.records == []
    assert [kind for kind, _ in linear.asked] == [ATTACHMENTS, SEARCH]


def test_a_linear_url_in_any_text_wins_over_a_bare_id_in_an_earlier_one(monkeypatch, tmp_path):
    details = pr(body="UTF-8 fix, see ENG-1", comments=("", "Tracked in https://linear.app/acme/issue/ENG-2/login"))
    linear = Linear(issues={"ENG-1": issue("ENG-1"), "ENG-2": issue("ENG-2")})
    run = enrich(monkeypatch, tmp_path, {3: details}, linear=linear)

    assert [r.linear_issue_id for r in run.records] == ["ENG-2"]
    assert linear.asked[1:] == [(ISSUE, {"identifier": "ENG-2"})]


def test_only_the_first_bare_id_is_tried_even_when_it_names_no_issue(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-3": issue("ENG-3")})
    run = enrich(monkeypatch, tmp_path, {3: pr(body="Handle UTF-8 names", comments=("closes ENG-3",))}, linear=linear)

    assert [kind_and_vars for kind_and_vars in linear.asked if kind_and_vars[0] == ISSUE] == [(ISSUE, {"identifier": "UTF-8"})]
    assert run.result.no_match == 1


def test_an_id_in_the_pr_text_is_tried_before_the_branch_name(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-5": issue("ENG-5")})  # ENG-1 names no issue
    run = enrich(monkeypatch, tmp_path, {1: pr(body="Fixes ENG-1", branch="ENG-5-login")}, linear=linear)

    assert linear.asked[1:] == [(ISSUE, {"identifier": "ENG-1"}), (ISSUE, {"identifier": "ENG-5"})]
    assert [(r.linear_issue_id, r.match_confidence) for r in run.records] == [("ENG-5", "high")]


def test_the_branch_name_names_the_issue_only_at_its_start(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-5": issue("ENG-5"), "ENG-6": issue("ENG-6")})
    run = enrich(monkeypatch, tmp_path, {1: pr(branch="ENG-5-login"), 2: pr(branch="feature/ENG-6")}, linear=linear)

    assert [(r.linear_issue_id, r.match_confidence) for r in run.records] == [("ENG-5", "high")]
    assert (ISSUE, {"identifier": "ENG-6"}) not in linear.asked
    assert run.result.no_match == 1


def test_a_failed_lookup_falls_through_to_the_next_tier(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-4": issue("ENG-4")}, fail=(ATTACHMENTS,))
    run = enrich(monkeypatch, tmp_path, {4: pr(body="ENG-4")}, linear=linear)

    assert [kind for kind, _ in linear.asked] == [ATTACHMENTS, ISSUE]
    assert run.result.high_confidence == 1 and run.result.errors == 0


def test_a_search_by_title_and_body_links_with_medium_confidence(monkeypatch, tmp_path):
    query = f"Speed up search {'x' * 200}"
    linear = Linear(search={query: issue("OPS-9")})
    run = enrich(monkeypatch, tmp_path, {9: pr(title="Speed up search", body="x" * 300)}, linear=linear)

    assert linear.asked[-1] == (SEARCH, {"query": query, "first": 3})
    assert [(r.linear_issue_id, r.match_confidence) for r in run.records] == [("OPS-9", "medium")]
    assert run.result.medium_confidence == 1


def test_the_search_text_is_capped_at_500_characters(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {9: pr(title="t" * 600)})

    assert run.linear.asked[-1] == (SEARCH, {"query": "t" * 500, "first": 3})


def test_a_pr_with_no_title_or_body_text_is_not_searched(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {9: pr(title="   ")})

    assert [kind for kind, _ in run.linear.asked] == [ATTACHMENTS]
    assert run.result.no_match == 1


def test_a_pr_without_a_merge_commit_points_at_its_first_mapped_commit(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-1": issue("ENG-1")})
    run = enrich(monkeypatch, tmp_path, {4: pr(body="ENG-1", merge=None)}, mapping={"first": 4, "second": 4}, linear=linear)

    assert [r.commit_sha for r in run.records] == ["first"]


def test_an_unlinked_pr_is_counted_and_the_state_still_moves_past_it(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {9: pr(title="Bump deps")})

    assert run.result == EnrichmentResult(0, 0, 0, 1, 0)
    assert run.store.batches == []
    assert run.state.last_pr_number == 9
    assert run.state.enrichment_links == {}


def test_the_result_counts_what_the_store_reports_upserting(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-1": issue("ENG-1")})
    run = enrich(monkeypatch, tmp_path, {1: pr(body="ENG-1")}, linear=linear, store=Store(reports=0))

    assert len(run.records) == 1
    assert run.result.records_upserted == 0


def test_a_failing_pr_is_counted_as_an_error_and_the_batch_goes_on(monkeypatch, tmp_path, caplog):
    linear = Linear(issues={"ENG-3": issue("ENG-3")})
    prs = {1: None, 2: ["not", "an", "object"], 3: pr(body="ENG-3")}  # gh failed; gh gave odd JSON; fine
    with caplog.at_level(logging.WARNING, logger=linear_enricher.__name__):
        run = enrich(monkeypatch, tmp_path, prs, linear=linear)

    assert run.result == EnrichmentResult(1, 1, 0, 0, 2)
    assert run.fetched == [1, 2, 3]
    assert [(r.getMessage(), r.exc_info is not None) for r in caplog.records] == [("Error processing PR #2 for Linear enrichment", True)]


def test_malformed_saved_links_cost_only_the_pr_being_linked(monkeypatch, tmp_path):
    linear = Linear(attachments={f"{REPO_URL}/pull/1": issue("ENG-1")})
    saved = '{"last_pr_number": 0, "enrichment_links": null}'  # hand-edited: the run itself never writes this
    run = enrich(monkeypatch, tmp_path, {1: pr(), 2: pr()}, linear=linear, saved=saved)

    # PR 1's record is upserted before its link fails to save, so it counts as an error rather than a match.
    assert run.result == EnrichmentResult(records_upserted=1, high_confidence=0, medium_confidence=0, no_match=1, errors=1)
    assert run.state.last_pr_number == 2


def test_an_incremental_run_skips_prs_up_to_the_last_one_processed(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {4: pr(), 5: pr(), 6: pr()}, saved=EnrichmentState(last_pr_number=5))

    assert run.fetched == [6]
    assert run.state.last_pr_number == 6


def test_a_full_run_processes_every_pr_whatever_the_state_says(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {4: pr(), 5: pr(), 6: pr()}, saved=EnrichmentState(last_pr_number=5), full=True)

    assert run.fetched == [4, 5, 6]


def test_a_run_with_nothing_new_asks_nothing_and_leaves_the_state_file_alone(monkeypatch, tmp_path):
    saved = '{"last_pr_number": 9, "enrichment_links": {}}'  # not as the enricher writes it, so any save shows
    run = enrich(monkeypatch, tmp_path, {8: pr()}, saved=saved)

    assert run.result == EnrichmentResult(0, 0, 0, 0, 0)
    assert run.fetched == [] and run.linear.asked == []
    assert (tmp_path / "out" / ".enrichment_state.json").read_text() == saved


def test_a_repo_without_merged_prs_saves_no_state(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {}, mapping={})

    assert run.result == EnrichmentResult(0, 0, 0, 0, 0)
    assert not (tmp_path / "out" / ".enrichment_state.json").exists()


def test_by_default_the_state_lives_in_the_repo_and_200_prs_are_mapped(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {9: pr()}, default_output_dir=True)

    assert run.mapped_with == [200]
    assert (tmp_path / ".code-intel" / ".enrichment_state.json").exists()
    assert run.state.last_pr_number == 9


def test_an_empty_api_key_is_refused(tmp_path):
    with pytest.raises(ValueError, match="Linear API key is required"):
        linear_enricher.enrich_with_linear_issues(tmp_path, Store(), "")  # pyright: ignore[reportArgumentType]


def test_long_issue_text_is_cut_to_the_embedding_window_and_the_metadata_limit(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-1": issue("ENG-1", "T", "d" * 10_000)})
    run = enrich(monkeypatch, tmp_path, {1: pr(body="ENG-1")}, linear=linear)

    (record,) = run.records
    assert len(record.content) == 8000 and record.content.startswith("T\n\nddd")
    assert len(record.raw_text) == 2048 and record.raw_text.startswith("T ddd")


def test_an_issue_without_a_description_is_its_title_and_comments(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-1": issue("ENG-1", "Title only", None, "a comment")})
    run = enrich(monkeypatch, tmp_path, {1: pr(body="ENG-1")}, linear=linear)

    assert [(r.content, r.raw_text) for r in run.records] == [("Title only\n\na comment", "Title only ")]
