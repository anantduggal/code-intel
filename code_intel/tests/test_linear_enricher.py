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


def issue(identifier: str, title: str = "Issue title", description: str = "Issue text", *comments: str) -> dict[str, Any]:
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
    the query kinds that answer with GraphQL errors."""

    attachments: dict[str, dict[str, Any]] = field(default_factory=dict)
    issues: dict[str, dict[str, Any]] = field(default_factory=dict)
    search: dict[str, dict[str, Any]] = field(default_factory=dict)
    fail: tuple[str, ...] = ()
    asked: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def query(self, _client: object, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        kind = {
            linear_enricher._ATTACHMENTS_QUERY: ATTACHMENTS,
            linear_enricher._ISSUE_BY_IDENTIFIER_QUERY: ISSUE,
            linear_enricher._ISSUE_SEARCH_QUERY: SEARCH,
        }[query]
        self.asked.append((kind, variables))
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


class Store:
    def __init__(self) -> None:
        self.batches: list[list[IntentRecord]] = []

    def upsert_batch(self, records: list[IntentRecord]) -> int:
        self.batches.append(list(records))
        return len(records)


@dataclass
class Run:
    result: EnrichmentResult
    records: list[IntentRecord]
    state: EnrichmentState
    fetched: list[int]
    linear: Linear


def enrich(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    prs: dict[int, Any],
    *,
    mapping: dict[str, int] | None = None,
    linear: Linear | None = None,
    last_pr: int | None = None,
    full: bool = False,
) -> Run:
    """Run the enricher over ``prs`` (PR number -> ``gh`` details, or None when ``gh`` fails)."""
    linear = linear or Linear()
    fetched: list[int] = []

    def fetch(_repo: Path, number: int) -> Any:
        fetched.append(number)
        return prs[number]

    monkeypatch.setattr(linear_enricher, "_build_pr_mapping", lambda _repo, _max: dict(mapping or {f"c{n}": n for n in prs}))
    monkeypatch.setattr(linear_enricher, "_fetch_pr_details_for_enrichment", fetch)
    monkeypatch.setattr(linear_enricher, "_get_repo_url", lambda _repo: REPO_URL)
    monkeypatch.setattr(linear_enricher, "_linear_query", linear.query)
    out = tmp_path / "out"
    if last_pr is not None:
        EnrichmentState(last_pr_number=last_pr).save(out)
    store = Store()
    result = linear_enricher.enrich_with_linear_issues(
        tmp_path,
        store,  # pyright: ignore[reportArgumentType] - records upserts in place of Pinecone
        "lin_key",
        full_enrichment=full,
        output_dir=out,
    )
    records = [record for batch in store.batches for record in batch]
    return Run(result, records, EnrichmentState.load(out), fetched, linear)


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
    assert run.state.last_pr_number == 7
    assert run.state.enrichment_links == {"7": {"linear_issue_id": "ENG-7"}}


def test_a_linear_url_in_any_text_wins_over_a_bare_id_in_an_earlier_one(monkeypatch, tmp_path):
    details = pr(body="UTF-8 fix, see ENG-1", comments=("", "Tracked in https://linear.app/acme/issue/ENG-2/login"))
    linear = Linear(issues={"ENG-1": issue("ENG-1"), "ENG-2": issue("ENG-2")})
    run = enrich(monkeypatch, tmp_path, {3: details}, linear=linear)

    assert [r.linear_issue_id for r in run.records] == ["ENG-2"]
    assert linear.asked[1:] == [(ISSUE, {"identifier": "ENG-2"})]


def test_a_bare_id_in_the_body_names_the_issue_when_no_text_has_a_url(monkeypatch, tmp_path):
    linear = Linear(issues={"UTF-8": issue("UTF-8")})  # the first bare match wins, even one that is no team's issue
    run = enrich(monkeypatch, tmp_path, {3: pr(body="Handle UTF-8 names", comments=("closes ENG-3",))}, linear=linear)

    assert linear.asked[1] == (ISSUE, {"identifier": "UTF-8"})
    assert run.result.high_confidence == 1


def test_the_branch_name_names_the_issue_only_at_its_start(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-5": issue("ENG-5"), "ENG-6": issue("ENG-6")})
    run = enrich(monkeypatch, tmp_path, {1: pr(branch="ENG-5-login"), 2: pr(branch="feature/ENG-6")}, linear=linear)

    assert [r.linear_issue_id for r in run.records] == ["ENG-5"]
    assert (ISSUE, {"identifier": "ENG-6"}) not in linear.asked
    assert run.result.no_match == 1


def test_a_failed_lookup_falls_through_to_the_next_tier(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-4": issue("ENG-4")}, fail=(ATTACHMENTS,))
    run = enrich(monkeypatch, tmp_path, {4: pr(body="ENG-4")}, linear=linear)

    assert [kind for kind, _ in linear.asked] == [ATTACHMENTS, ISSUE]
    assert run.result.high_confidence == 1 and run.result.errors == 0


def test_a_search_by_title_and_body_links_with_medium_confidence(monkeypatch, tmp_path):
    body = "x" * 300
    query = f"Speed up search {'x' * 200}"
    linear = Linear(search={query: issue("OPS-9")})
    run = enrich(monkeypatch, tmp_path, {9: pr(title="Speed up search", body=body)}, linear=linear)

    assert linear.asked[-1] == (SEARCH, {"query": query, "first": 3})
    assert [(r.linear_issue_id, r.match_confidence) for r in run.records] == [("OPS-9", "medium")]
    assert run.result.medium_confidence == 1


def test_a_pr_without_a_merge_commit_points_at_its_first_mapped_commit(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-1": issue("ENG-1")})
    run = enrich(monkeypatch, tmp_path, {4: pr(body="ENG-1", merge=None)}, mapping={"first": 4, "second": 4}, linear=linear)

    assert [r.commit_sha for r in run.records] == ["first"]


def test_an_unlinked_pr_is_counted_and_the_state_still_moves_past_it(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {9: pr(title="Bump deps")})

    assert run.result == EnrichmentResult(0, 0, 0, 1, 0)
    assert run.records == []
    assert run.state.last_pr_number == 9
    assert run.state.enrichment_links == {}


def test_a_failing_pr_is_counted_as_an_error_and_the_batch_goes_on(monkeypatch, tmp_path, caplog):
    linear = Linear(issues={"ENG-3": issue("ENG-3")})
    prs = {1: None, 2: ["not", "an", "object"], 3: pr(body="ENG-3")}  # gh failed; gh gave odd JSON; fine
    with caplog.at_level(logging.WARNING, logger=linear_enricher.__name__):
        run = enrich(monkeypatch, tmp_path, prs, linear=linear)

    assert run.result == EnrichmentResult(1, 1, 0, 0, 2)
    assert run.fetched == [1, 2, 3]
    assert [r.getMessage() for r in caplog.records] == ["Error processing PR #2 for Linear enrichment"]


def test_an_incremental_run_skips_prs_up_to_the_last_one_processed(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {4: pr(), 5: pr(), 6: pr()}, last_pr=5)

    assert run.fetched == [6]
    assert run.state.last_pr_number == 6


def test_a_full_run_processes_every_pr_whatever_the_state_says(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {4: pr(), 5: pr(), 6: pr()}, last_pr=5, full=True)

    assert run.fetched == [4, 5, 6]


def test_a_run_with_nothing_new_asks_nothing_and_leaves_the_state_alone(monkeypatch, tmp_path):
    out = tmp_path / "out"
    EnrichmentState(last_pr_number=9, enrichment_links={"9": {"linear_issue_id": "ENG-9"}}).save(out)
    before = (out / ".enrichment_state.json").read_bytes()
    run = enrich(monkeypatch, tmp_path, {8: pr(), 9: pr()})

    assert run.result == EnrichmentResult(0, 0, 0, 0, 0)
    assert run.fetched == [] and run.linear.asked == []
    assert (out / ".enrichment_state.json").read_bytes() == before


def test_a_repo_without_merged_prs_saves_no_state(monkeypatch, tmp_path):
    run = enrich(monkeypatch, tmp_path, {}, mapping={})

    assert run.result == EnrichmentResult(0, 0, 0, 0, 0)
    assert not (tmp_path / "out" / ".enrichment_state.json").exists()


def test_an_empty_api_key_is_refused(tmp_path):
    with pytest.raises(ValueError, match="Linear API key is required"):
        linear_enricher.enrich_with_linear_issues(tmp_path, Store(), "")  # pyright: ignore[reportArgumentType]


def test_long_issue_text_is_cut_to_the_embedding_window_and_the_metadata_limit(monkeypatch, tmp_path):
    linear = Linear(issues={"ENG-1": issue("ENG-1", "T", "d" * 10_000)})
    run = enrich(monkeypatch, tmp_path, {1: pr(body="ENG-1")}, linear=linear)

    (record,) = run.records
    assert len(record.content) == 8000 and record.content.startswith("T\n\nddd")
    assert len(record.raw_text) == 2048 and record.raw_text.startswith("T ddd")
