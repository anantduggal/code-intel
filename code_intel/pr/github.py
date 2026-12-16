"""Just enough of the GitHub REST API for the pull-request report: read the event, upsert one comment, post a review.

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


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"GitHub API {status}: {message}")
        self.status = status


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
        self._client = httpx.Client(
            base_url=(api_url or os.environ.get("GITHUB_API_URL") or DEFAULT_API).rstrip("/"),
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "code-intel-pr"},
            timeout=timeout, transport=transport,
        )

    def _request(self, method: str, path: str, **kw: Any) -> Any:
        resp = self._client.request(method, path, **kw)
        if resp.status_code >= 400:
            try:
                msg = resp.json().get("message", resp.text)
            except ValueError:
                msg = resp.text
            raise GitHubError(resp.status_code, msg)
        return resp.json() if resp.content else None

    def find_comment(self, number: int, marker: str) -> dict[str, Any] | None:
        """The first comment on the pull request whose body carries ``marker`` (paginated)."""
        page = 1
        while True:
            batch = self._request("GET", f"/repos/{self.repo}/issues/{number}/comments",
                                  params={"per_page": 100, "page": page})
            for c in batch or []:
                if marker in (c.get("body") or ""):
                    return c
            if not batch or len(batch) < 100:
                return None
            page += 1

    def upsert_comment(self, number: int, body: str, marker: str) -> tuple[str, dict[str, Any]]:
        """Edit the marked comment in place, or create it. Returns (``updated`` | ``created``, comment)."""
        existing = self.find_comment(number, marker)
        if existing is not None:
            return "updated", self._request("PATCH", f"/repos/{self.repo}/issues/comments/{existing['id']}",
                                            json={"body": body})
        return "created", self._request("POST", f"/repos/{self.repo}/issues/{number}/comments", json={"body": body})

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

    def close(self) -> None:
        self._client.close()
