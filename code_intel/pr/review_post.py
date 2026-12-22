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
- **Fixed threads close.** When a later push no longer has a finding, its inline thread gets a "fixed in <sha>" reply
  and is resolved, so the open threads are the problems that are still there. Only when the findings are complete
  (the checks ran, none failed, none were cut). Otherwise a finding that is missing is unknown, not fixed. A
  finding that comes back reopens the thread code-intel resolved; a thread a person resolved, or reopened after
  code-intel's reply, is theirs and is left alone.
"""

from __future__ import annotations

import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Literal

from code_intel.pr.diff import FileDiff

REVIEW_MARKER = "<!-- code-intel:review -->"
_KEY = "<!-- code-intel:finding:{} -->"
_KEY_RE = re.compile(r"<!-- code-intel:finding:([0-9a-zA-Z_-]+) -->")
_MARK = "<!-- code-intel:{}:{} -->"  # (fixed | reopened, finding id) on code-intel's replies in a thread
_MARK_RE = re.compile(r"<!-- code-intel:(fixed|reopened):([0-9a-zA-Z_-]+) -->")
_ICON = {"error": "🔴", "warning": "🟡", "info": "🔵"}
#: Findings listed per review body; the rest are counted (GitHub caps a body at 65,536 characters).
_BODY_LIMIT = 40
_EVIDENCE_LIMIT = 4


def anchorable(diffs: list[FileDiff], path: str, line: int | None, side: str) -> bool:
    """True if GitHub shows ``path:line`` on ``side`` in this pull request's diff: a changed line, the line a deletion
    follows (shown as context), or a new file."""
    if not path or not line:
        return False
    for d in diffs:
        if side == "LEFT":
            if d.old_path == path:
                return any(lo <= line <= hi for lo, hi in d.old_ranges)
        elif d.path == path:
            return d.status == "added" or line in d.deletions or any(lo <= line <= hi for lo, hi in d.ranges)
    return False


def _where(path: str, line: int | None) -> str:
    return f"`{path}:{line}`" if line else f"`{path}`"


def comment_body(f: dict[str, Any]) -> str:
    """The inline comment for one finding: what is wrong, the evidence a reviewer cannot see in the diff, the fix."""
    lines = [f"{_icon(f)} **{f.get('title') or f.get('rule', 'finding')}**", ""]
    if f.get("message"):
        lines += [f["message"], ""]
    lines += _evidence(f.get("evidence") or [])
    if f.get("suggestion"):
        lines += [f"**Fix:** {f['suggestion']}", ""]
    if f.get("tests"):
        lines += ["Tests that reach it: " + ", ".join(f"`{t}`" for t in f["tests"][:5]), ""]
    lines.append(_KEY.format(f["id"]))
    return "\n".join(lines)


def _icon(f: dict[str, Any]) -> str:
    return _ICON.get(f.get("severity", ""), "⚪")


def _evidence(ev: list[dict[str, Any]]) -> list[str]:
    """One line per place the evidence points at, marked when it is outside the pull request; the rest counted."""
    if not ev:
        return []
    lines = []
    for e in ev[:_EVIDENCE_LIMIT]:
        outside = "" if e.get("in_diff") else " (not in this pull request)"
        lines.append(f"- {_where(e.get('path', ''), e.get('line'))}{outside}: {e.get('note', '')}".rstrip(": "))
    if len(ev) > _EVIDENCE_LIMIT:
        lines.append(f"- …and {len(ev) - _EVIDENCE_LIMIT} more")
    return [*lines, ""]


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
            plan.inline.append({"path": f["path"], "line": f["line"], "side": side, "body": comment_body(f), "_finding": f})
        else:
            plan.in_body.append(f)
    return plan


def posted_keys(texts: list[str]) -> set[str]:
    """Finding ids already on the pull request, from the bodies of its review comments and reviews."""
    return {m for t in texts for m in _KEY_RE.findall(t or "")}


def review_body(plan: ReviewPlan, all_in_body: bool = False) -> str:
    """The review's own text: a one-line tally, then every finding that has no inline comment."""
    posting = [p["_finding"] for p in plan.inline] + plan.in_body
    lines = [REVIEW_MARKER, _tally(posting), ""]
    if plan.inline and not all_in_body:
        lines.append(f"{len(plan.inline)} on the changed lines below.")
    if plan.already_posted:
        lines.append(f"{plan.already_posted} posted on an earlier push and not repeated.")
    lines += _listed(posting if all_in_body else plan.in_body, "Findings:" if all_in_body else "Not on a line of this diff:")
    return "\n".join(lines).rstrip() + "\n"


def _tally(findings: list[dict[str, Any]]) -> str:
    """The review's first line: how many findings of each severity this push posts, worst first."""
    counts = Counter(f.get("severity", "info") for f in findings)
    tally = " · ".join(f"{_ICON.get(s, '')} {n} {s}" for s, n in sorted(counts.items(), key=lambda kv: _rank(kv[0])))
    return f"**code-intel review**: {tally}" if tally else "**code-intel review**"


def _listed(findings: list[dict[str, Any]], heading: str) -> list[str]:
    """The findings the review's text lists, at most _BODY_LIMIT, each with its key so a later push finds it."""
    if not findings:
        return []
    lines = ["", heading, ""]
    lines += [
        f"- {_icon(f)} {_where(f.get('path', ''), f.get('line'))}: **{f.get('title') or f.get('rule')}** {_KEY.format(f['id'])}"
        for f in findings[:_BODY_LIMIT]
    ]
    if len(findings) > _BODY_LIMIT:
        lines.append(f"- …and {len(findings) - _BODY_LIMIT} more (`code-intel pr --json` lists every finding)")
    return lines


def _rank(sev: str) -> int:
    return {"error": 0, "warning": 1, "info": 2}.get(sev, 3)


def review_event(findings: list[dict[str, Any]], mode: str) -> str:
    """COMMENT, unless asked to block and a new finding is an error (then REQUEST_CHANGES)."""
    if mode == "request-changes" and any(f.get("severity") == "error" for f in findings):
        return "REQUEST_CHANGES"
    return "COMMENT"


def post_review(
    client: Any, number: int, head_sha: str, findings: list[dict[str, Any]], diffs: list[FileDiff], mode: str = "comment"
) -> str:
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
        client.create_review(number, head_sha, review_body(plan), comments, event=event)
        return f"review: {len(plan.inline)} inline, {len(plan.in_body)} in the body ({event})"
    except GitHubError as exc:
        if exc.status != 422 or not comments:
            raise
        # GitHub's diff did not show one of the anchors (it computes hunks itself): keep the review, lose the anchors.
        client.create_review(number, head_sha, review_body(plan, all_in_body=True), [], event=event)
        return f"review: {len(fresh)} in the body (GitHub rejected an inline anchor) ({event})"


def checks_complete(report: dict[str, Any]) -> bool:
    """True when ``report["findings"]`` is every finding the checks found: they ran, did not fail, and nothing was cut.
    Only then does a finding's absence mean it was fixed."""
    checks = report.get("checks")
    if "findings" not in report or not isinstance(checks, dict) or checks.get("error"):
        return False
    return not any("not shown" in str(n) for n in checks.get("notes") or [])  # engine.filter_report's cut


@dataclass
class ThreadPlan:
    resolve: list[tuple[dict[str, Any], str, bool]] = field(default_factory=list)  # (thread, finding id, reply first)
    reopen: list[tuple[dict[str, Any], str]] = field(default_factory=list)


def plan_threads(threads: list[dict[str, Any]], current: set[str]) -> ThreadPlan:
    """Which code-intel threads to resolve (their finding is gone) and which to reopen (it came back).

    A thread is code-intel's when its first comment carries exactly one finding key. Its later code-intel replies
    carry a mark (fixed / reopened), so the thread's own text says what code-intel did last, and nothing is stored
    anywhere else.
    """
    plan = ThreadPlan()
    for t in threads:
        fid = _finding_of(t)
        if fid is None:
            continue
        action = _thread_action(t, fid, current)
        if action == "reopen":
            plan.reopen.append((t, fid))
        elif action:
            plan.resolve.append((t, fid, action == "reply-and-resolve"))
    return plan


def _finding_of(thread: dict[str, Any]) -> str | None:
    """The finding a code-intel thread is about; None for a thread code-intel did not open."""
    bodies = thread.get("bodies") or []
    keys = _KEY_RE.findall(bodies[0]) if bodies else []
    return keys[0] if len(keys) == 1 and thread.get("comment_id") else None


def _thread_action(thread: dict[str, Any], fid: str, current: set[str]) -> Literal["reply-and-resolve", "resolve", "reopen"] | None:
    """What one code-intel thread needs. None: nothing, or the call is a person's (they resolved or reopened it)."""
    bodies = thread["bodies"]
    last_is_our_fix = ("fixed", fid) in _MARK_RE.findall(bodies[-1])
    if fid in current:
        return "reopen" if thread.get("resolved") and last_is_our_fix else None
    if thread.get("resolved"):
        return None
    marks = _marks_for(fid, bodies[1:])
    if not marks or marks[-1] == "reopened":
        return "reply-and-resolve"
    # replied "fixed" before but the resolve did not go through: retry it. Otherwise a person reopened it: theirs now
    return "resolve" if last_is_our_fix else None


def _marks_for(fid: str, replies: list[str]) -> list[str]:
    """What code-intel said about *fid* in these replies, oldest first: "fixed" / "reopened"."""
    return [kind for body in replies for kind, mid in _MARK_RE.findall(body) if mid == fid]


def sync_threads(client: Any, number: int, head_sha: str, report: dict[str, Any]) -> str:
    """Resolve the threads of findings this push fixed, reopen those that came back. Returns a one-line summary.
    A GitHub error here is reported, never raised: the comment and the review are already posted."""
    from code_intel.pr.github import GitHubError

    if not checks_complete(report):
        return "threads: left as they are (the checks did not all run, so a missing finding is not a fixed one)"
    current = {f["id"] for f in report["findings"] if f.get("id")}
    t0 = time.perf_counter()
    try:
        plan = plan_threads(client.review_threads(number), current)
    except GitHubError as exc:
        return f"threads: not read ({exc})"
    resolved, reopened, failed = _apply_thread_plan(client, number, head_sha[:8], plan)
    # The time is printed because it is GitHub's (one GraphQL read, plus a reply and a mutation per thread changed):
    # the job log is where it gets measured.
    line = f"threads: {resolved} resolved as fixed, {reopened} reopened"
    line += f" in {round((time.perf_counter() - t0) * 1000)} ms"
    return line + (f" ({len(failed)} failed: {failed[0]})" if failed else "")


def _apply_thread_plan(client: Any, number: int, short: str, plan: ThreadPlan) -> tuple[int, int, list[str]]:
    """Carry out *plan*: (threads resolved, threads reopened, GitHub errors). One failure never stops the others."""
    from code_intel.pr.github import GitHubError

    resolved, reopened, failed = 0, 0, []
    for t, fid, reply in plan.resolve:
        try:
            if reply:
                body = f"✅ Fixed in `{short}`: the checks no longer report this.\n\n" + _MARK.format("fixed", fid)
                client.reply_to_review_comment(number, t["comment_id"], body)
            client.set_thread_resolved(t["id"], True)
            resolved += 1
        except GitHubError as exc:
            failed.append(str(exc))
    for t, fid in plan.reopen:
        try:
            client.set_thread_resolved(t["id"], False)
            client.reply_to_review_comment(number, t["comment_id"], f"↩️ Reported again in `{short}`.\n\n" + _MARK.format("reopened", fid))
            reopened += 1
        except GitHubError as exc:
            failed.append(str(exc))
    return resolved, reopened, failed
