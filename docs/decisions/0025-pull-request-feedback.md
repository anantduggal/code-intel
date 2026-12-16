# 0025. Pull-request feedback: one comment that is edited, one review per push for new findings only

**Status:** Accepted: the comment and the hunk mapping in `46e29a5`..`873a85f`, the inline review
(`code-intel pr --review`) in `c3a34c5`.

## Context

A pull request's diff shows what changed but not what depends on it. The callers that break are in files the diff
never touched, so a reviewer cannot see them. Three things decide whether feedback on a pull request helps or adds
noise:

- **What counts as changed.** Treating every symbol in a touched file as changed reports 468 changed symbols for click
  8.3.2...8.3.3 (32 files). The hunks touch 41. A blast radius seeded from 468 symbols is mostly noise.
- **Where the report lives.** CI runs on every push. A new comment per push buries the discussion under copies of
  the report.
- **What GitHub accepts.** An inline review comment must sit on a line GitHub shows in the pull request's diff, or
  GitHub rejects the whole review (422). A review, unlike a comment, cannot be edited in place.

## Decision

- **Changed means a changed line inside the symbol.** `git diff -U0` hunks are mapped to the innermost symbol that
  contains them (a method, not its class). A symbol whose whole span is new lines, and whose name was not removed, is
  `added`.
- **One sticky comment.** A hidden marker (`<!-- code-intel:pr-report -->`) finds the comment again, and each push
  edits it. On a fork's read-only token, the report goes to the job summary and the job still passes.
- **Findings as one review, anchored only where GitHub shows the line.** A finding becomes an inline comment only
  when its line is a changed line of its file on its side: the new line (`RIGHT`), or the deleted line (`LEFT`, on
  the path before a rename). Every other finding is listed in the review body.
- **Each finding once.** Every finding's id is hidden in its comment, and the ids already on the pull request
  (inline comments and earlier review bodies) are skipped. A push with nothing new posts no review. The checks hash
  the id from the rule and the symbol, not the line, so moving code does not re-post it.
- **A refused anchor falls back to the body.** If GitHub still returns 422, the same findings are posted once more,
  all in the body.
- **Blocking is opt-in.** `request-changes` applies only when a new finding is an error; the default is a comment.

## Alternatives

- **File-level change mapping.** Eleven times noisier on click (468 against 41 changed symbols).
- **A new comment per push.** Buries the conversation; the edited comment says the same thing in one place.
- **Snap a finding to the nearest changed line.** A comment on the wrong line is worse than an entry in the body: it
  reads as a claim about code it is not about.
- **Re-post the review on every push, or dismiss and re-create it.** Repeats findings people are already answering,
  and dismissing loses their threads.
- **Dedupe by path and line.** Lines move on every push, so the same finding would be posted again.

## Evidence

- Change mapping: `code-intel diff-impact 8.3.2...8.3.3` on click (graph at 8.3.3) lists 41 changed symbols; the
  file-level count is 468 (`6814c97`).
- `code_intel/tests/test_pr_report.py` covers one comment created and then edited on the next push, a dry run, a
  fork's 403 that exits 0, and `--fail-on`.
- `code_intel/tests/test_pr_review.py` runs against a fake GitHub with reviews. It covers RIGHT and LEFT inline
  comments plus a body entry; a second push that posts nothing; a 422 that posts everything in the body;
  REQUEST_CHANGES only for a new error; and anchoring on a renamed file's old path. One test runs the real graph
  checks and requires every finding they report to be posted once under its own id, inline exactly when its anchor
  is a changed line.
- The extra diff read under `--review` costs 35 ms (median of 5) on click 8.3.2...8.3.3.

## Consequences

- The checks must keep finding ids stable across pushes, so a change to the id formula re-posts every open finding
  once.
- A finding about a context line (unchanged, but shown by GitHub near a change) goes to the body, not inline. That is
  conservative on purpose.
- When a later push fixes a finding, its thread stays open. Resolving it needs the ids posted compared with the ids in
  the new report, which is follow-up work.
- The tests use a fake GitHub API. Real pull requests are what check the anchor rule on renamed files and the
  permission to request changes (a token cannot request changes on a pull request its own user opened).
