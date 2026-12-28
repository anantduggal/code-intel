"""`code-intel pr --review`, later pushes: a finding that is gone resolves its thread, one that is back reopens it.

The fake GitHub keeps review threads the way GitHub does: each inline review comment opens one, replies append to
it, and the GraphQL API lists and resolves them. The findings are the ones test_pr_review builds from the fixture's
real diff; a "push" here is the same pull request with fewer (or all) of them.
"""

from __future__ import annotations

import json
from collections.abc import Iterable

import httpx
import pytest

from code_intel.pr.github import graphql_url
from code_intel.pr.review_post import ThreadPlan, checks_complete, plan_threads
from code_intel.tests.review_fixture import build_head_db, make_shop_pr_repo
from code_intel.tests.test_pr_report import invoke_pr, write_event
from code_intel.tests.test_pr_review import FakeGitHubWithReviews, run_pr

CHECKS = {"schema": "code-intel.review/1", "notes": []}
ALL = {"aaa111", "bbb222", "ccc333"}  # aaa111 and bbb222 are inline (threads); ccc333 is in the review body


@pytest.fixture(scope="module")
def shop(tmp_path_factory):
    """The review tests' shop pull request (same helpers, built once for this module)."""
    root = make_shop_pr_repo(tmp_path_factory.mktemp("threadshop") / "repo")
    return root, build_head_db(root, tmp_path_factory.mktemp("threaddb"))


class FakeGitHubWithThreads(FakeGitHubWithReviews):
    def __init__(self, resolve_error: str | None = None) -> None:
        super().__init__()
        self.threads: list[dict] = []
        self.resolve_error = resolve_error
        self.graphql_calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/graphql" and "viewerDidAuthor" not in json.loads(request.content)["query"]:
            self.graphql_calls += 1
            return self._graphql(json.loads(request.content))
        if request.method == "POST" and path.startswith(f"/repos/{self.repo}/pulls/7/comments/") and path.endswith("/replies"):
            cid = int(path.split("/")[-2])
            thread = next(t for t in self.threads if t["comments"][0]["id"] == cid)
            reply = {"id": 5000 + sum(len(t["comments"]) for t in self.threads), "body": json.loads(request.content)["body"]}
            thread["comments"].append(reply)
            self.review_comments.append(reply)
            return httpx.Response(201, json=reply)
        before = len(self.review_comments)
        resp = super().handler(request)
        for c in self.review_comments[before:]:  # each new inline comment opens a thread
            self.threads.append({"id": f"T{len(self.threads) + 1}", "resolved": False, "comments": [c]})
        return resp

    def _graphql(self, payload: dict) -> httpx.Response:
        query, var = payload["query"], payload["variables"]
        if "reviewThreads" in query:
            assert (var["owner"], var["name"], var["number"]) == ("octo", "shop", 7)
            nodes = [
                {
                    "id": t["id"],
                    "isResolved": t["resolved"],
                    "comments": {"nodes": [{"databaseId": c["id"], "body": c["body"]} for c in t["comments"]]},
                }
                for t in self.threads
            ]
            page = {"pageInfo": {"hasNextPage": False, "endCursor": None}, "nodes": nodes}
            return httpx.Response(200, json={"data": {"repository": {"pullRequest": {"reviewThreads": page}}}})
        if self.resolve_error:
            return httpx.Response(200, json={"data": None, "errors": [{"message": self.resolve_error}]})
        thread = next(t for t in self.threads if t["id"] == var["id"])
        thread["resolved"] = "unresolveReviewThread" not in query
        return httpx.Response(200, json={"data": {"x": {"thread": {"isResolved": thread["resolved"]}}}})

    def thread_of(self, fid: str) -> dict:
        return next(t for t in self.threads if f"code-intel:finding:{fid} " in t["comments"][0]["body"])


def push(shop, tmp_path, monkeypatch, fake, only=ALL, checks=CHECKS, *extra):
    res = run_pr(shop, tmp_path, monkeypatch, fake, "--post", *extra, only=only, checks=checks)
    assert res.exit_code == 0, res.output
    return res.output


@pytest.mark.parametrize(
    ("status", "reply"),
    [
        (200, {"errors": [{"message": "API rate limit exceeded"}]}),
        (200, {"data": {"node": None}}),
        (200, {"data": {"node": {}}}),
        (502, {"message": "Bad Gateway"}),
    ],
)
def test_unknown_comment_ownership_leaves_the_comment_but_posts_the_review_once(shop, tmp_path, monkeypatch, status, reply):
    fake = FakeGitHubWithThreads()
    event = write_event(tmp_path, shop[0])
    assert invoke_pr(shop, event, fake, monkeypatch, "--post").exit_code == 0
    before = [c["body"] for c in fake.comments]
    fake.tells_nothing = httpx.Response(status, json=reply)
    for note in ("new build", "next push"):
        res = invoke_pr(shop, event, fake, monkeypatch, "--post", "--review", "--note", note)
        assert res.exit_code == 0 and "the comment was not updated" in res.output, res.output
        assert [c["body"] for c in fake.comments] == before
        assert len(fake.reviews) == 1 and len(fake.review_comments) == 2


def test_a_fixed_finding_s_thread_is_resolved_and_reopened_when_it_comes_back(shop, tmp_path, monkeypatch):
    fake = FakeGitHubWithThreads()
    out = push(shop, tmp_path, monkeypatch, fake)
    assert "review: 2 inline, 1 in the body" in out and "threads: 0 resolved as fixed, 0 reopened in " in out
    assert len(fake.threads) == 2

    out = push(shop, tmp_path, monkeypatch, fake, only={"bbb222", "ccc333"})  # this push fixed aaa111
    assert "threads: 1 resolved as fixed, 0 reopened in " in out and "review: nothing new" in out
    fixed, kept = fake.thread_of("aaa111"), fake.thread_of("bbb222")
    assert fixed["resolved"] and "Fixed in `" in fixed["comments"][-1]["body"]
    assert not kept["resolved"] and len(kept["comments"]) == 1

    out = push(shop, tmp_path, monkeypatch, fake, only={"bbb222", "ccc333"})  # the same again: nothing to do
    assert "threads: 0 resolved as fixed, 0 reopened in " in out and len(fixed["comments"]) == 2

    out = push(shop, tmp_path, monkeypatch, fake)  # aaa111 is back
    assert "threads: 0 resolved as fixed, 1 reopened in " in out and "review: nothing new" in out
    assert not fixed["resolved"] and "Reported again in `" in fixed["comments"][-1]["body"]
    assert len(fake.reviews) == 1  # the thread came back to life; the finding was not posted a second time

    out = push(shop, tmp_path, monkeypatch, fake, only={"bbb222", "ccc333"})  # fixed again
    assert "threads: 1 resolved as fixed, 0 reopened in " in out and fixed["resolved"]


def test_incomplete_checks_resolve_nothing(shop, tmp_path, monkeypatch):
    """A crashed or cut check run reports fewer findings without anything being fixed."""
    fake = FakeGitHubWithThreads()
    push(shop, tmp_path, monkeypatch, fake)
    calls = fake.graphql_calls
    for checks in (
        {"schema": "code-intel.review/1", "error": "RuntimeError: boom"},
        {"schema": "code-intel.review/1", "notes": ["3 lower-ranked finding(s) not shown"]},
    ):
        out = push(shop, tmp_path, monkeypatch, fake, set(), checks)
        assert "threads: left as they are" in out
    assert fake.graphql_calls == calls and not any(t["resolved"] for t in fake.threads)
    assert not checks_complete({"findings": []}) and checks_complete({"findings": [], "checks": CHECKS})


def test_keep_fixed_leaves_threads_alone(shop, tmp_path, monkeypatch):
    fake = FakeGitHubWithThreads()
    push(shop, tmp_path, monkeypatch, fake)
    calls = fake.graphql_calls
    out = push(shop, tmp_path, monkeypatch, fake, {"ccc333"}, CHECKS, "--keep-fixed")
    assert "threads:" not in out and fake.graphql_calls == calls


def test_a_refused_resolve_is_reported_and_the_job_still_passes(shop, tmp_path, monkeypatch):
    fake = FakeGitHubWithThreads(resolve_error="Resource not accessible by integration")
    push(shop, tmp_path, monkeypatch, fake)
    out = push(shop, tmp_path, monkeypatch, fake, {"ccc333"})
    assert "threads: 0 resolved as fixed, 0 reopened in " in out and "(2 failed: GitHub API 200: Resource not accessible" in out
    # Each thread got its "fixed" reply once; the next push retries only the resolve, without a second reply.
    assert all(len(t["comments"]) == 2 for t in fake.threads)
    fake.resolve_error = None
    out = push(shop, tmp_path, monkeypatch, fake, {"ccc333"})
    assert "threads: 2 resolved as fixed" in out and all(len(t["comments"]) == 2 for t in fake.threads)


def _thread(resolved, *bodies, tid="T"):
    return {"id": tid, "resolved": resolved, "comment_id": 1, "bodies": list(bodies)}


KEY, FIXED, BACK = ("<!-- code-intel:finding:f1 -->", "<!-- code-intel:fixed:f1 -->", "<!-- code-intel:reopened:f1 -->")


def test_threads_a_person_owns_are_left_alone():
    def plan(*threads: dict, current: Iterable[str] = ()) -> ThreadPlan:
        return plan_threads(list(threads), set(current))

    # a person resolved it ("won't fix"); the finding is still reported: not reopened
    assert plan(_thread(True, KEY, "we accept this"), current={"f1"}).reopen == []
    # a person reopened it after code-intel's "fixed" and said why: not resolved again
    assert plan(_thread(False, KEY, FIXED, "still broken on Windows")).resolve == []
    # code-intel replied but the resolve failed: resolve again, without a second reply
    assert [(fid, reply) for _, fid, reply in plan(_thread(False, KEY, FIXED)).resolve] == [("f1", False)]
    # reopened by code-intel, fixed again: reply and resolve
    assert [reply for _, _, reply in plan(_thread(False, KEY, FIXED, BACK)).resolve] == [True]
    # a thread a person opened, even one that quotes a key twice, is not code-intel's
    assert plan(_thread(False, "nit: rename this"), _thread(False, KEY + KEY)) == ThreadPlan()


def test_graphql_endpoint_follows_the_rest_root():
    assert graphql_url("https://api.github.com") == "https://api.github.com/graphql"
    assert graphql_url("https://ghe.example.com/api/v3/") == "https://ghe.example.com/api/graphql"
