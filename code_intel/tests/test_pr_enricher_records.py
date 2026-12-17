"""The intent records PR enrichment builds from ``gh pr view`` JSON: one for the PR's description, one per review text."""

from __future__ import annotations

import pytest

from code_intel.intent.models import IntentRecord
from code_intel.intent.pr_enricher import _build_pr_description_record, _build_pr_review_records

LONG = "This changes how cart totals round; see the receipt test for the half-cent case."


def test_a_described_pr_becomes_one_record_with_its_title_and_body():
    pr = {
        "title": "Fix cart totals",
        "body": "Totals were off by one.",
        "mergedAt": "2026-01-02T03:04:05Z",
        "author": {"login": "ann"},
        "files": [{"path": "shop/cart.py"}, {"path": "", "filename": "shop/views.py"}, "odd", {}],
    }

    assert _build_pr_description_record(pr, 12, "abc") == IntentRecord(
        _id="pr_desc:12",
        content="Fix cart totals\n\nTotals were off by one.",
        source_type="pr_description",
        commit_sha="abc",
        pr_number=12,
        author="ann",
        date="2026-01-02T03:04:05Z",
        file_paths=["shop/cart.py", "shop/views.py"],
        symbol_ids=[],
        annotation_type="",
        raw_text="Totals were off by one.",
    )


def test_a_files_path_wins_over_its_filename():
    record = _build_pr_description_record({"title": "T", "files": [{"path": "a.py", "filename": "b.py"}]}, 1, "s")

    assert record is not None and record.file_paths == ["a.py"]


def test_a_pr_without_a_body_is_described_by_its_title_alone():
    record = _build_pr_description_record({"title": "Fix cart totals"}, 12, "abc")

    assert record is not None
    assert (record.content, record.raw_text) == ("Fix cart totals", "Fix cart totals")


@pytest.mark.parametrize("pr", [{}, {"title": "  ", "body": "\n"}], ids=["nothing", "only whitespace"])
def test_a_pr_with_no_title_or_body_text_has_no_description_record(pr):
    assert _build_pr_description_record(pr, 12, "abc") is None


def test_the_description_is_capped_for_the_embedding_model_and_the_metadata():
    record = _build_pr_description_record({"title": "T", "body": "b" * 9000}, 12, "abc")

    assert record is not None
    assert (len(record.content), len(record.raw_text)) == (8000, 2048)


@pytest.mark.parametrize("author", [None, "ann", {"name": "Ann"}], ids=["null", "a string", "no login"])
def test_an_author_without_a_login_is_empty(author):
    pr: dict[str, object] = {"title": "T", "author": author, "comments": [{"body": LONG, "author": author}]}

    record = _build_pr_description_record(pr, 12, "abc")
    (review,) = _build_pr_review_records(pr, 12, "abc")

    assert record is not None and (record.author, review.author) == ("", "")


def test_the_description_and_its_raw_text_keep_the_start_of_long_text():
    body = "".join(f"{i:05d} " for i in range(2000))
    record = _build_pr_description_record({"title": "T", "body": body}, 12, "abc")

    assert record is not None
    assert (record.content, record.raw_text) == (f"T\n\n{body}"[:8000], body[:2048])


def test_comments_then_reviews_become_records_numbered_across_both():
    pr = {
        "mergedAt": "2026-01-02T03:04:05Z",
        "author": {"login": "pr-author"},
        "files": [{"path": "a.py"}],
        "comments": [{"body": LONG, "author": {"login": "ann"}}],
        "reviews": [{"body": LONG + " (review)", "author": {"login": "bob"}}],
    }

    records = _build_pr_review_records(pr, 12, "abc")

    assert [(r._id, r.author, r.content, r.raw_text) for r in records] == [
        ("pr_review:12:0", "ann", LONG, LONG),
        ("pr_review:12:1", "bob", LONG + " (review)", LONG + " (review)"),
    ]
    assert {(r.source_type, r.commit_sha, r.pr_number, r.date) for r in records} == {("pr_review", "abc", 12, "2026-01-02T03:04:05Z")}
    assert {(tuple(r.file_paths), tuple(r.symbol_ids), r.annotation_type) for r in records} == {((), (), "")}


def test_a_review_without_an_author_is_not_credited_to_the_pr_author():
    (review,) = _build_pr_review_records({"author": {"login": "pr-author"}, "reviews": [{"body": LONG}]}, 12, "abc")

    assert review.author == ""


@pytest.mark.parametrize(
    "body",
    [
        "",
        "   ",
        "a" * 19,
        "   " + "a" * 19 + "   ",
        "LGTM" + "!" * 16,
        "lgtm" + " " * 16 + ".",
        "nit: please rename this variable to something clearer",
        "NIT: please rename this variable to something clearer",
        "👍" * 20,
    ],
    ids=["empty", "blank", "19 characters", "19 after stripping", "LGTM", "lgtm", "nit", "NIT", "emoji only"],
)
def test_trivial_review_texts_get_no_record_and_no_number(body):
    pr: dict[str, object] = {"comments": [{"body": body}, {"body": LONG}]}

    assert [r._id for r in _build_pr_review_records(pr, 12, "abc")] == ["pr_review:12:0"]


@pytest.mark.parametrize(
    "body",
    ["a" * 20, "LGTM, but please also update the changelog", "nitpicking aside, the rounding is right now"],
    ids=["20 characters", "LGTM with more to say", "starts with nit but not nit:"],
)
def test_review_texts_of_20_characters_or_more_that_say_something_get_a_record(body):
    (review,) = _build_pr_review_records({"comments": [{"body": body}]}, 12, "abc")

    assert review.content == body


def test_a_review_text_is_stored_as_written():
    body = f"  {LONG}\n"
    (review,) = _build_pr_review_records({"comments": [{"body": body}]}, 12, "abc")

    assert (review.content, review.raw_text) == (body, body)


def test_review_texts_keep_their_start_when_capped():
    body = "".join(f"{i:05d} " for i in range(2000))
    (record,) = _build_pr_review_records({"reviews": [{"body": body}]}, 12, "abc")

    assert (record.content, record.raw_text) == (body[:8000], body[:2048])


def test_a_body_that_is_not_text_is_read_as_text():
    (record,) = _build_pr_review_records({"comments": [{"body": 123456789012345678901}]}, 4, "s")
    assert record.content == "123456789012345678901"


def test_a_comment_or_review_field_that_is_not_a_list_is_skipped():
    pr = {"comments": {"body": LONG}, "reviews": [{"body": LONG}]}

    assert [r.raw_text for r in _build_pr_review_records(pr, 12, "abc")] == [LONG]


def test_items_that_are_not_objects_or_have_no_body_are_skipped():
    pr: dict[str, object] = {"reviews": [None, "text", {"author": {"login": "x"}}, {"body": LONG}]}

    assert [r._id for r in _build_pr_review_records(pr, 12, "abc")] == ["pr_review:12:0"]
