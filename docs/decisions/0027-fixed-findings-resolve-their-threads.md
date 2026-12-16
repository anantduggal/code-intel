# 0027. A fixed finding resolves its review thread; only complete checks may say "fixed"

**Status:** Proposed (commit "feat(pr): resolve the review thread of a finding a later push fixed, reopen it if it
comes back"). Extends [0025](0025-pull-request-feedback.md).

## Context

`code-intel pr --review` posts each finding once, inline on the line it is about. Each inline comment opens a
review thread. When a later push fixes the problem, the thread stays open. On a long pull request, the open threads
then mix problems that are gone with problems that remain, and someone has to check each one by hand.

Closing them automatically has three ways to go wrong:
- **a finding can be missing without being fixed.** The checks may have crashed (the report then has
  `findings: []` and `checks.error`), or the list may have been cut to the top N. Treating either as "fixed" would
  resolve every thread on the pull request at once;
- **a person may own the thread.** They resolved it to mean "won't fix", or reopened it to say "still broken".
  Undoing that overrides a human decision;
- **a run can fail halfway.** The reply posts but the resolve is refused (a token without permission, an API
  error). A naive retry replies "fixed" again on every push.

## Decision

- Threads change only when the findings are **complete**: the checks ran, did not fail, and nothing was cut. Any
  other report leaves every thread as it is and says so in the log.
- A thread is code-intel's only when its first comment carries exactly one finding key. A thread opened by a person,
  even one that quotes a key, is never touched.
- Its finding is gone and the thread is open: reply "Fixed in `<sha>`" and resolve it. Its finding is back and
  code-intel resolved it: reopen it and reply "Reported again". Code-intel resolved it when the thread's last
  comment is its own "fixed" reply.
- What code-intel did is recorded in the thread itself, as a hidden mark on each reply (`fixed:<id>` or
  `reopened:<id>`). Nothing is stored outside GitHub, so any later run (a re-run job, a new runner) reads the same
  state. A failed resolve is retried without a second reply.
- Errors here are printed, never raised: the comment and the review are already posted, and a thread is not worth a
  red job. On by default with `--review`; `resolve-fixed: "false"` / `--keep-fixed` turns it off.

## Alternatives

- **Resolve when the line changed (GitHub's "outdated").** Any edit near the line marks it outdated, fixed or not,
  and a fix in another file never does. The finding's own id (rule + symbol) is the only signal that is about the
  problem.
- **Keep state in a file or a cache.** It goes missing across runners and re-runs, and it can disagree with what
  people did on GitHub. The thread's own comments cannot.
- **Reopen whatever is resolved when the finding is back.** That undoes a person's "won't fix" on every push.
- **Delete fixed comments.** That loses the conversation, which may hold the reason for the fix.

## Evidence

- `code_intel/tests/test_pr_threads.py` (6 tests), with a fake GitHub that keeps threads as GitHub does (REST
  replies, GraphQL list, resolve and unresolve). It covers:
  - push 1 posts two inline threads;
  - push 2, without one finding, resolves exactly that thread with one "Fixed in" reply;
  - push 3, the same again, changes nothing;
  - push 4, with the finding back, reopens it and posts no second review;
  - push 5 resolves it again.
- In the same file:
  - a crashed check run and a cut list both leave every thread alone and make no GraphQL call;
  - a refused resolve is reported, and the job passes. The retry resolves without replying twice;
  - a person's resolve and reopen are respected (unit test of `plan_threads`).
- Three mutants (ignore `checks.error`, reopen without "code-intel resolved it", resolve without looking at the
  marks) each fail at least one test.
- Cost: one GraphQL read per push, plus one reply and one mutation per thread that changes. It has not been timed
  against GitHub; the log line prints the time ("threads: … in N ms"), so the first real pull request measures it.

## Consequences

- Open code-intel threads on a pull request are the problems the latest push still has.
- The token needs to resolve threads. If it cannot, the log says so, and the threads stay open with a "fixed"
  reply.
- A finding whose id changes (its rule or symbol was renamed) looks fixed, and a new thread opens for the new id.
  That is correct for the old id, and the cost is one extra thread.
