"""`code-intel pr --review`: the report's findings as one GitHub review, inline where GitHub can anchor them.

The findings are built here from the fixture's real diff (an error on a changed line, a note on a removed line, a
warning in a file the pull request never touched), so these tests pin the delivery, not any one check.
"""

from __future__ import annotations

import json

import httpx
import pytest
from click.testing import CliRunner

from code_intel.cli import cli
from code_intel.pr.diff import FileDiff, read_diff
from code_intel.pr.review_post import (
    REVIEW_MARKER,
    anchorable,
    plan_review,
    posted_keys,
    review_event,
)
from code_intel.tests.review_fixture import build_head_db, make_shop_pr_repo
from code_intel.tests.test_pr_report import FakeGitHub, write_event


class FakeGitHubWithReviews(FakeGitHub):
    """Adds pull-request reviews and their inline comments to the fake (one page each)."""

    def __init__(self, reject_inline: bool = False) -> None:
        super().__init__()
        self.reviews: list[dict] = []
        self.review_comments: list[dict] = []
        self.reject_inline = reject_inline

    def handler(self, request: httpx.Request) -> httpx.Response:
        pulls = f"/repos/{self.repo}/pulls/7"
        path, page = request.url.path, request.url.params.get("page", "1")
        if request.method == "GET" and path == f"{pulls}/comments":
            self.requests.append((request.method, path))
            return httpx.Response(200, json=self.review_comments if page == "1" else [])
        if request.method == "GET" and path == f"{pulls}/reviews":
            self.requests.append((request.method, path))
            return httpx.Response(200, json=self.reviews if page == "1" else [])
        if request.method == "POST" and path == f"{pulls}/reviews":
            self.requests.append((request.method, path))
            review = json.loads(request.content)
            if self.reject_inline and review["comments"]:
                return httpx.Response(422, json={"message": "Pull request review thread line must be part of the diff"})
            self.reviews.append(review)
            self.review_comments += [{"id": 900 + len(self.review_comments) + i, **c} for i, c in enumerate(review["comments"])]
            return httpx.Response(200, json={"id": len(self.reviews)})
        return super().handler(request)


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    root = make_shop_pr_repo(tmp_path_factory.mktemp("revshop") / "repo")
    db = build_head_db(root, tmp_path_factory.mktemp("revdb"))
    return root, db


def _findings(root) -> list[dict]:
    (cart,) = [d for d in read_diff(str(root), "main...HEAD") if d.path == "shop/cart.py"]
    changed, removed = cart.ranges[0][0], cart.old_ranges[0][0]
    return [
        {"id": "aaa111", "rule": "broken-call", "severity": "error", "title": "`price_of` takes a new argument",
         "message": "One caller still passes the old arguments.", "path": "shop/cart.py", "line": changed,
         "side": "RIGHT", "evidence": [{"path": "shop/orders.py", "line": 4, "note": "calls price_of(p)",
                                       "in_diff": False}],
         "suggestion": "Pass the new argument at that call.", "tests": ["tests/test_checkout.py::test_checkout_empty"]},
        {"id": "bbb222", "rule": "public-api-break", "severity": "info", "title": "old body of `price_of` removed",
         "message": "", "path": "shop/cart.py", "line": removed, "side": "LEFT"},
        {"id": "ccc333", "rule": "untested-hub-change", "severity": "warning", "title": "`checkout` has no test",
         "message": "", "path": "shop/checkout.py", "line": 1, "side": "RIGHT"},
    ]


def run_pr(shop, tmp_path, monkeypatch, fake, *extra, findings=True, real_checks=False, only=None, checks=None):
    """`pr --review` with these findings injected (and the graph checks off), or with the real checks. *only* keeps
    the findings with those ids (a later push that fixed the others); *checks* is the report's checks section."""
    root, db = shop
    import code_intel.pr.report as report_mod

    real = report_mod.build_report

    def with_findings(*a, **kw):
        report = real(*a, **kw)
        if findings:
            report["findings"] = [f for f in _findings(root) if only is None or f["id"] in only]
        if checks is not None:
            report["checks"] = checks
        return report

    if not real_checks:
        monkeypatch.setattr(report_mod, "build_report", with_findings)
        extra = (*extra, "--no-checks")
    if fake is not None:
        monkeypatch.setattr("code_intel.pr.commands._transport", lambda: httpx.MockTransport(fake.handler))
    else:
        monkeypatch.setattr("code_intel.pr.commands._transport", lambda: pytest.fail("a dry run must not call GitHub"))
    return CliRunner().invoke(
        cli, ["pr", "--event", str(write_event(tmp_path, root)), "--db", str(db), "--repo", str(root), "--review", *extra],
        env={"GITHUB_TOKEN": "t0ken", "GITHUB_API_URL": "https://api.github.test", "GITHUB_STEP_SUMMARY": "",
             "GITHUB_GRAPHQL_URL": None},
        catch_exceptions=False,
    )


def test_findings_go_inline_where_github_can_anchor_them_and_are_posted_once(shop, tmp_path, monkeypatch):
    fake = FakeGitHubWithReviews()
    res = run_pr(shop, tmp_path, monkeypatch, fake, "--post")
    assert res.exit_code == 0, res.output
    assert "review: 2 inline, 1 in the body (COMMENT)" in res.output
    (review,) = fake.reviews
    assert review["event"] == "COMMENT" and REVIEW_MARKER in review["body"]
    sides = sorted((c["side"], c["path"]) for c in review["comments"])
    assert sides == [("LEFT", "shop/cart.py"), ("RIGHT", "shop/cart.py")]
    error = next(c for c in review["comments"] if c["side"] == "RIGHT")
    assert "`shop/orders.py:4` (not in this pull request)" in error["body"] and "**Fix:**" in error["body"]
    assert "`shop/checkout.py:1`" in review["body"]  # an unchanged file: listed in the body, not anchored
    assert posted_keys([review["body"], *(c["body"] for c in review["comments"])]) == {"aaa111", "bbb222", "ccc333"}

    again = run_pr(shop, tmp_path, monkeypatch, fake, "--post")
    assert "review: nothing new (3 finding(s) already on the pull request)" in again.output
    assert len(fake.reviews) == 1  # the sticky comment was edited again, but no second review


def test_request_changes_only_when_a_new_finding_is_an_error(shop, tmp_path, monkeypatch):
    fake = FakeGitHubWithReviews()
    run_pr(shop, tmp_path, monkeypatch, fake, "--post", "--review-event", "request-changes")
    assert fake.reviews[0]["event"] == "REQUEST_CHANGES"
    assert review_event([{"severity": "warning"}], "request-changes") == "COMMENT"
    assert review_event([{"severity": "error"}], "comment") == "COMMENT"


def test_a_rejected_anchor_still_posts_every_finding_in_the_body(shop, tmp_path, monkeypatch):
    fake = FakeGitHubWithReviews(reject_inline=True)
    res = run_pr(shop, tmp_path, monkeypatch, fake, "--post")
    assert res.exit_code == 0, res.output
    (review,) = fake.reviews
    assert review["comments"] == [] and posted_keys([review["body"]]) == {"aaa111", "bbb222", "ccc333"}


def test_dry_run_shows_where_each_finding_would_go(shop, tmp_path, monkeypatch):
    res = run_pr(shop, tmp_path, monkeypatch, None)
    assert res.exit_code == 0, res.output
    assert "== review (dry run): 2 inline, 1 in the review body" in res.output
    assert "RIGHT [error broken-call]" in res.output and "LEFT [info public-api-break]" in res.output
    assert "(body) shop/checkout.py:1 [warning untested-hub-change]" in res.output


def test_without_a_findings_section_nothing_is_posted(shop, tmp_path, monkeypatch):
    fake = FakeGitHubWithReviews()
    res = run_pr(shop, tmp_path, monkeypatch, fake, "--post", findings=False)
    assert "review: not posted, the report has no findings section" in res.output and fake.reviews == []


def test_anchors_follow_the_side_of_the_diff():
    diffs = [FileDiff(path="a.py", old_path="a.py", status="modified", ranges=[(10, 12)], old_ranges=[(10, 11)]),
             FileDiff(path="new.py", old_path="", status="added", ranges=[(1, 30)]),
             FileDiff(path="b.py", old_path="old_b.py", status="renamed", ranges=[(3, 3)], old_ranges=[(5, 5)])]
    assert anchorable(diffs, "a.py", 11, "RIGHT") and not anchorable(diffs, "a.py", 13, "RIGHT")
    assert anchorable(diffs, "a.py", 10, "LEFT") and not anchorable(diffs, "a.py", 12, "LEFT")
    assert anchorable(diffs, "new.py", 25, "RIGHT")
    assert anchorable(diffs, "old_b.py", 5, "LEFT") and not anchorable(diffs, "b.py", 5, "LEFT")  # LEFT = the old path
    assert not anchorable(diffs, "a.py", None, "RIGHT") and not anchorable(diffs, "c.py", 1, "RIGHT")
    plan = plan_review([{"id": "x", "path": "a.py", "line": 11}, {"id": "y", "path": "c.py", "line": 1},
                        {"path": "a.py", "line": 11}], diffs, posted={"y"})
    assert [p["path"] for p in plan.inline] == ["a.py"] and plan.in_body == [] and plan.already_posted == 1


def test_the_real_checks_findings_are_posted_with_their_ids(shop, tmp_path, monkeypatch):
    """The contract between the checks and the delivery: every finding the checks report is posted once, inline
    exactly when its anchor is a changed line of this diff, under the checks' own id."""
    root, db = shop
    report = json.loads(CliRunner().invoke(
        cli, ["pr", "--base", "main", "--head", "HEAD", "--db", str(db), "--repo", str(root), "--json"],
        env={"GITHUB_EVENT_PATH": ""}, catch_exceptions=False).output)
    findings = report["findings"]
    assert findings, "the fixture's new, uncalled function should give the checks at least one finding"
    diffs = read_diff(str(root), "main...HEAD")
    fake = FakeGitHubWithReviews()
    res = run_pr(shop, tmp_path, monkeypatch, fake, "--post", real_checks=True)
    assert res.exit_code == 0, res.output
    (review,) = fake.reviews
    inline = {(c["path"], c["line"], c["side"]) for c in review["comments"]}
    for f in findings:
        side = f.get("side", "RIGHT")
        assert ((f["path"], f["line"], side) in inline) == anchorable(diffs, f["path"], f["line"], side), f
    assert posted_keys([review["body"], *(c["body"] for c in review["comments"])]) == {f["id"] for f in findings}
