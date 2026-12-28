"""Just enough of the GitHub API for the pull-request report: read the event, upsert one comment, post a review, and
(GraphQL, the only API that has them) read, resolve and reopen the review's threads.

Uses httpx (a core dependency). ``transport`` lets tests swap in ``httpx.MockTransport``; nothing here runs unless a
command is asked to post.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

DEFAULT_API = "https://api.github.com"

#: A pull request's review threads, each with its comments in order (the first is the one that opened the thread).
_THREADS = """
query($owner: String!, $name: String!, $number: Int!, $after: String) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes { id isResolved comments(first: 100) { nodes { databaseId body } } }
      }
    }
  }
}"""


def graphql_url(api_url: str) -> str:
    """The GraphQL endpoint next to a REST root: api.github.com/graphql, or <host>/api/graphql on GitHub Enterprise."""
    api = api_url.rstrip("/")
    return api[: -len("/v3")] + "/graphql" if api.endswith("/api/v3") else api + "/graphql"


class GitHubUnavailable(RuntimeError):
    """No usable reply, or an exhausted quota. Stop even if the request was for an optional step."""


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


class NotTold(GitHubError):
    """GitHub did not say who wrote a comment. It is left as it is, and no other one is written: that would be one more
    with every push."""


@dataclass
class PullRequestEvent:
    number: int
    base_sha: str
    head_sha: str
    repo: str  # owner/name
    base_ref: str = ""
    head_ref: str = ""
    head_repo: str = ""  # owner/name of the head (differs for a fork)

    @property
    def from_fork(self) -> bool:
        return bool(self.head_repo) and self.head_repo != self.repo


def read_event(path: str | Path) -> PullRequestEvent:
    """Parse a ``pull_request`` / ``pull_request_target`` event payload (``$GITHUB_EVENT_PATH``)."""
    data = json.loads(Path(path).read_text())
    pr = data.get("pull_request")
    if not pr:
        raise ValueError("the event has no pull_request: run this on pull_request events (or pass --base/--head)")
    repo = (data.get("repository") or {}).get("full_name") or (pr.get("base", {}).get("repo") or {}).get("full_name", "")
    return PullRequestEvent(
        number=int(pr.get("number") or data.get("number")),
        base_sha=pr["base"]["sha"],
        head_sha=pr["head"]["sha"],
        repo=repo,
        base_ref=pr["base"].get("ref", ""),
        head_ref=pr["head"].get("ref", ""),
        head_repo=((pr["head"].get("repo") or {}).get("full_name") or ""),
    )


class GitHub:
    def __init__(self, token: str, repo: str, api_url: str | None = None, transport: httpx.BaseTransport | None = None,
                 timeout: float = 30.0) -> None:
        self.repo = repo
        api = (api_url or os.environ.get("GITHUB_API_URL") or DEFAULT_API).rstrip("/")
        self._graphql = os.environ.get("GITHUB_GRAPHQL_URL") or graphql_url(api)
        self._client = httpx.Client(
            base_url=api,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "code-intel-pr"},
            timeout=timeout, transport=transport,
        )
        # One run reads the comments once: `code-intel pr` looks for the marked comment before rendering (the last
        # report's state is in it) and again to edit it. A client lives for one run, so the answer cannot go stale.
        self._found: dict[tuple[int, str], dict[str, Any] | None] = {}

    def _request(self, method: str, path: str, **kw: Any) -> Any:
        try:
            resp = self._client.request(method, path, **kw)
        except httpx.TimeoutException as exc:
            raise GitHubUnavailable("GitHub did not respond in time") from exc
        except httpx.RequestError as exc:
            raise GitHubUnavailable("the connection to GitHub failed") from exc
        if resp.status_code == 429 or (
            resp.status_code == 403 and (resp.headers.get("X-RateLimit-Remaining") == "0" or "Retry-After" in resp.headers)
        ):
            raise GitHubUnavailable(f"GitHub rate limit reached (HTTP {resp.status_code})")
        if resp.status_code >= 400:
            try:
                data = resp.json()
            except ValueError:
                data = None
            msg = data.get("message", resp.text) if isinstance(data, dict) else resp.text
            raise GitHubError(resp.status_code, msg)
        try:
            data = resp.json()
        except ValueError as exc:
            raise GitHubUnavailable("GitHub did not return valid JSON") from exc
        # An empty page of comments is []. An absent or malformed page must never authorize a create.
        if not isinstance(data, list if method == "GET" else dict) or (
            isinstance(data, list) and not all(isinstance(row, dict) for row in data)
        ):
            raise GitHubUnavailable("GitHub returned an unexpected response")
        return data

    def find_comment(self, number: int, marker: str) -> dict[str, Any] | None:
        """The first comment of this token's own account on the pull request whose body carries ``marker`` (paginated;
        listed once per client). Anybody can write the marker into a comment, and a token that may write can edit it."""
        if (number, marker) not in self._found:
            self._found[number, marker] = self._find_comment(number, marker)
        return self._found[number, marker]

    def _find_comment(self, number: int, marker: str) -> dict[str, Any] | None:
        page = 1
        while True:
            batch = self._request("GET", f"/repos/{self.repo}/issues/{number}/comments",
                                  params={"per_page": 100, "page": page})
            for c in batch or []:
                if marker in (c.get("body") or "") and self._wrote(c.get("node_id")):
                    return c
            if not batch or len(batch) < 100:
                return None
            page += 1

    def _wrote(self, comment: str | None) -> bool:
        """Whether this token's account wrote the comment with that node id. Only GraphQL says so: the token of an Action
        may not ask for its own name."""
        try:
            data = self.graphql("query($id: ID!) { node(id: $id) { ... on Comment { viewerDidAuthor } } }", {"id": comment})
        except GitHubError as exc:
            raise NotTold(exc.status, f"it does not say who wrote the earlier comment ({exc})") from exc
        wrote = (data.get("node") or {}).get("viewerDidAuthor")
        if not isinstance(wrote, bool):
            raise NotTold(200, "it does not say who wrote the earlier comment")
        return wrote

    def upsert_comment(self, number: int, body: str, marker: str) -> tuple[str, dict[str, Any]]:
        """Edit the marked comment in place, or create it. Returns (``updated`` | ``created``, comment)."""
        existing = self.find_comment(number, marker)
        if existing is not None:
            action, comment = "updated", self._request("PATCH", f"/repos/{self.repo}/issues/comments/{existing['id']}",
                                                        json={"body": body})
        else:
            action, comment = "created", self._request("POST", f"/repos/{self.repo}/issues/{number}/comments", json={"body": body})
        self._found[number, marker] = comment
        return action, comment

    def create_review(self, number: int, commit_id: str, body: str, comments: list[dict[str, Any]],
                      event: str = "COMMENT") -> dict[str, Any]:
        """Post a pull-request review with inline comments (``path``, ``line``, ``side``, ``body``)."""
        return self._request("POST", f"/repos/{self.repo}/pulls/{number}/reviews",
                             json={"commit_id": commit_id, "body": body, "event": event, "comments": comments})

    def _paged(self, path: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self._request("GET", path, params={"per_page": 100, "page": page}) or []
            out.extend(batch)
            if len(batch) < 100:
                return out
            page += 1

    def list_reviews(self, number: int) -> list[dict[str, Any]]:
        """Every review on the pull request (paginated: a long-lived pull request can pass 100)."""
        return self._paged(f"/repos/{self.repo}/pulls/{number}/reviews")

    def list_review_comments(self, number: int) -> list[dict[str, Any]]:
        """Every inline review comment on the pull request (paginated)."""
        return self._paged(f"/repos/{self.repo}/pulls/{number}/comments")

    def graphql(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """Run a GraphQL query or mutation; GitHub reports its errors in the body of a 200, raised here."""
        data = self._request("POST", self._graphql, json={"query": query, "variables": variables}) or {}
        if data.get("errors"):
            raise GitHubError(200, "; ".join(str(e.get("message", e)) for e in data["errors"]))
        return data.get("data") or {}

    def review_threads(self, number: int) -> list[dict[str, Any]]:
        """Every review thread on the pull request: ``id``, ``resolved``, ``comment_id`` (the REST id of its first
        comment, which replies attach to) and ``bodies`` (every comment's text, in order)."""
        owner, name = self.repo.split("/", 1)
        out: list[dict[str, Any]] = []
        after = None
        while True:
            data = self.graphql(_THREADS, {"owner": owner, "name": name, "number": number, "after": after})
            conn = data["repository"]["pullRequest"]["reviewThreads"]
            for n in conn["nodes"]:
                comments = n["comments"]["nodes"]
                out.append({"id": n["id"], "resolved": n["isResolved"],
                            "comment_id": comments[0]["databaseId"] if comments else None,
                            "bodies": [c.get("body") or "" for c in comments]})
            if not conn["pageInfo"]["hasNextPage"]:
                return out
            after = conn["pageInfo"]["endCursor"]

    def reply_to_review_comment(self, number: int, comment_id: int, body: str) -> dict[str, Any]:
        """Reply in the thread that review comment ``comment_id`` opened."""
        return self._request("POST", f"/repos/{self.repo}/pulls/{number}/comments/{comment_id}/replies",
                             json={"body": body})

    def set_thread_resolved(self, thread_id: str, resolved: bool) -> None:
        mutation = "resolveReviewThread" if resolved else "unresolveReviewThread"
        self.graphql(f"mutation($id: ID!) {{ {mutation}(input: {{threadId: $id}}) {{ thread {{ isResolved }} }} }}",
                     {"id": thread_id})

    def close(self) -> None:
        self._client.close()
