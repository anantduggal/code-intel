"""Post a pull request's findings as ONE GitHub review, with inline comments on the lines they are about.

The checks decide what to say (``report["findings"]``, in the ``code-intel.review/1`` finding shape: ``id``, ``rule``,
``severity``, ``title``, ``message``, ``path``/``line``/``side``, ``evidence``, ``suggestion``, ``tests``). This
module decides how GitHub shows it, which has rules of its own:

- **Anchors.** GitHub rejects the whole review (422) if one inline comment sits on a line its diff does not show. So
  a finding goes inline only when its line is a changed line of that file in this diff: an added or changed line on
  the head side (``RIGHT``), or a removed line on the base side (``LEFT``). Every other finding (a caller in a file
  the pull request never touched, say) is listed in the review body, so nothing is dropped.
- **Once per finding.** A review is not edited in place like the sticky comment, and re-posting on every push would
  bury the conversation. Each finding carries a hidden key with its id, which the checks keep stable across pushes
  (it hashes the rule and the symbol, not the line). Keys already on the pull request, inline or in an earlier
  review's body, are skipped, and a push with nothing new posts no review.
- **A fallback.** If GitHub still rejects an anchor, the same findings are posted once more, all in the body: a review
  in the body is better than none.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from code_intel.pr.diff import FileDiff

REVIEW_MARKER = "<!-- code-intel:review -->"
_KEY = "<!-- code-intel:finding:{} -->"
_KEY_RE = re.compile(r"<!-- code-intel:finding:([0-9a-zA-Z_-]+) -->")
_ICON = {"error": "🔴", "warning": "🟡", "info": "🔵"}
#: Findings listed per review body; the rest are counted (GitHub caps a body at 65,536 characters).
_BODY_LIMIT = 40
_EVIDENCE_LIMIT = 4


def anchorable(diffs: list[FileDiff], path: str, line: int | None, side: str) -> bool:
    """True if GitHub shows ``path:line`` on ``side`` in this pull request's diff (a changed line, or a new file)."""
    if not path or not line:
        return False
    for d in diffs:
        if side == "LEFT":
            if d.old_path == path:
                return any(lo <= line <= hi for lo, hi in d.old_ranges)
        elif d.path == path:
            return d.status == "added" or any(lo <= line <= hi for lo, hi in d.ranges)
    return False


def _where(path: str, line: int | None) -> str:
    return f"`{path}:{line}`" if line else f"`{path}`"


def comment_body(f: dict[str, Any]) -> str:
    """The inline comment for one finding: what is wrong, the evidence a reviewer cannot see in the diff, the fix."""
    lines = [f"{_ICON.get(f.get('severity', ''), '⚪')} **{f.get('title') or f.get('rule', 'finding')}**", ""]
    if f.get("message"):
        lines += [f["message"], ""]
    ev = f.get("evidence") or []
    if ev:
        for e in ev[:_EVIDENCE_LIMIT]:
            outside = "" if e.get("in_diff") else " (not in this pull request)"
            lines.append(f"- {_where(e.get('path', ''), e.get('line'))}{outside}: {e.get('note', '')}".rstrip(": "))
        if len(ev) > _EVIDENCE_LIMIT:
            lines.append(f"- …and {len(ev) - _EVIDENCE_LIMIT} more")
        lines.append("")
    if f.get("suggestion"):
        lines += [f"**Fix:** {f['suggestion']}", ""]
    if f.get("tests"):
        lines += ["Tests that reach it: " + ", ".join(f"`{t}`" for t in f["tests"][:5]), ""]
    lines.append(_KEY.format(f["id"]))
    return "\n".join(lines)


@dataclass
class ReviewPlan:
    inline: list[dict[str, Any]] = field(default_factory=list)  # GitHub review comments: path, line, side, body
    in_body: list[dict[str, Any]] = field(default_factory=list)  # findings GitHub could not anchor
    already_posted: int = 0

    @property
    def empty(self) -> bool:
        return not (self.inline or self.in_body)


def plan_review(findings: list[dict[str, Any]], diffs: list[FileDiff], posted: set[str] | None = None) -> ReviewPlan:
    """Split the findings not posted before into inline comments and body entries."""
    posted = posted or set()
    plan = ReviewPlan()
    for f in findings:
        if not f.get("id"):
            continue
        if f["id"] in posted:
            plan.already_posted += 1
            continue
        side = "LEFT" if f.get("side") == "LEFT" else "RIGHT"
        if anchorable(diffs, f.get("path", ""), f.get("line"), side):
            plan.inline.append({"path": f["path"], "line": f["line"], "side": side, "body": comment_body(f),
                                "_finding": f})
        else:
            plan.in_body.append(f)
    return plan


def posted_keys(texts: list[str]) -> set[str]:
    """Finding ids already on the pull request, from the bodies of its review comments and reviews."""
    return {m for t in texts for m in _KEY_RE.findall(t or "")}


def review_body(plan: ReviewPlan, findings: list[dict[str, Any]], all_in_body: bool = False) -> str:
    """The review's own text: a one-line tally, then every finding that has no inline comment."""
    listed = [p["_finding"] for p in plan.inline] + plan.in_body if all_in_body else plan.in_body
    by_sev: dict[str, int] = {}
    for f in [p["_finding"] for p in plan.inline] + plan.in_body:
        by_sev[f.get("severity", "info")] = by_sev.get(f.get("severity", "info"), 0) + 1
    tally = " · ".join(f"{_ICON.get(s, '')} {n} {s}" for s, n in sorted(by_sev.items(), key=lambda kv: _rank(kv[0])))
    lines = [REVIEW_MARKER, f"**code-intel review**: {tally}" if tally else "**code-intel review**", ""]
    if plan.inline and not all_in_body:
        lines.append(f"{len(plan.inline)} on the changed lines below.")
    if plan.already_posted:
        lines.append(f"{plan.already_posted} posted on an earlier push and not repeated.")
    if listed:
        lines += ["", "Not on a line of this diff:" if not all_in_body else "Findings:", ""]
        for f in listed[:_BODY_LIMIT]:
            lines.append(f"- {_ICON.get(f.get('severity', ''), '⚪')} {_where(f.get('path', ''), f.get('line'))}: "
                         f"**{f.get('title') or f.get('rule')}** {_KEY.format(f['id'])}")
        if len(listed) > _BODY_LIMIT:
            lines.append(f"- …and {len(listed) - _BODY_LIMIT} more (`code-intel pr --json` lists every finding)")
    return "\n".join(lines).rstrip() + "\n"


def _rank(sev: str) -> int:
    return {"error": 0, "warning": 1, "info": 2}.get(sev, 3)


def review_event(findings: list[dict[str, Any]], mode: str) -> str:
    """COMMENT, unless asked to block and a new finding is an error (then REQUEST_CHANGES)."""
    if mode == "request-changes" and any(f.get("severity") == "error" for f in findings):
        return "REQUEST_CHANGES"
    return "COMMENT"


def post_review(client: Any, number: int, head_sha: str, findings: list[dict[str, Any]], diffs: list[FileDiff],
                mode: str = "comment") -> str:
    """Post the findings not posted before as one review. Returns a one-line summary of what happened."""
    from code_intel.pr.github import GitHubError

    texts = [c.get("body", "") for c in client.list_review_comments(number)]
    texts += [r.get("body", "") for r in client.list_reviews(number)]
    plan = plan_review(findings, diffs, posted_keys(texts))
    if plan.empty:
        return f"review: nothing new ({plan.already_posted} finding(s) already on the pull request)"
    fresh = [p["_finding"] for p in plan.inline] + plan.in_body
    event = review_event(fresh, mode)
    comments = [{k: p[k] for k in ("path", "line", "side", "body")} for p in plan.inline]
    try:
        client.create_review(number, head_sha, review_body(plan, findings), comments, event=event)
        return f"review: {len(plan.inline)} inline, {len(plan.in_body)} in the body ({event})"
    except GitHubError as exc:
        if exc.status != 422 or not comments:
            raise
        # GitHub's diff did not show one of the anchors (it computes hunks itself): keep the review, lose the anchors.
        client.create_review(number, head_sha, review_body(plan, findings, all_in_body=True), [], event=event)
        return f"review: {len(fresh)} in the body (GitHub rejected an inline anchor) ({event})"
