# 0028. The pull-request comment carries its own state, so each push can say what it changed

**Status:** Accepted: the state block and the "since the last push" line in `932d735`. Extends
[0025](0025-pull-request-feedback.md).

## Context

[0025](0025-pull-request-feedback.md) made the report one comment, edited on every push, so a pull request is not
buried under a report per push. The cost of that choice is that the old report is gone. A reviewer who comes back
after a push sees the current report and has to work out from memory what the push did. Did it fix the finding they
asked about? Did it touch something new?

Saying what moved needs the last report's facts at the moment the next report is written. The run is a fresh CI job:
it has the graph for the new head and nothing else from the earlier run.

## Decision

The comment carries what the next run needs, in a hidden HTML comment under its marker:
`<!-- code-intel:state {...} -->`. It holds:

- the head the report was built at;
- 8-character hashes of the changed symbols' ids and of the callers outside the diff;
- the ids of the findings the comment shows (errors and warnings);
- the number of dependents;
- a version number.

`code-intel pr --post` already lists the pull request's comments to find the one it edits. That lookup now happens
before rendering, so the run reads the state from it and the edit reuses it. The new comment gets one line under its
title: new, fixed and still-open findings, symbols the push added to or dropped from the diff, callers that came or
went, and the change in dependents.

Two rules keep the line honest:

- **Findings are compared only when both runs' checks were complete.** That means no `checks.error` and no "not
  shown" note. Otherwise the line says "findings not compared", because a missing finding could be crashed or cut
  rather than fixed.
- **A list longer than 300 entries is stored as not kept.** It is then left out of the comparison, and the "no change"
  wording names only what was compared.

`--previous FILE` gives a dry run the same comparison against an earlier `--output` file.

## Alternatives

- **The review threads' marks** ([0027](0027-fixed-findings-resolve-their-threads.md)). They exist only for
  findings that were anchored inline and only with `--review`. They say nothing about changed symbols, callers or
  dependents, and reading them is a GraphQL round trip. The comment's state covers every run that posts a comment.
- **An Actions cache or artifact keyed by pull request.** This needs restore and save steps in every repository that
  uses the action. A cache can be evicted. Downloading an artifact from another run needs the `actions: read`
  permission and a lookup of that run. The comment is already read and written on every run.
- **Rebuilding the previous head's report.** This needs the previous head's graph. The action caches graphs per
  default-branch commit, not per pull-request push, so this would mean a second build on every push.
- **Showing the delta from the comment's visible text, with no hidden state.** The rendered tables are cut at 15 rows
  per section and change wording between versions. Parsing them would make the delta depend on display limits.
- **Full symbol ids instead of hashes.** These are readable when debugging, but a 300-symbol diff with long ids could
  take a large share of GitHub's 65,536-character comment limit. With 8 hex characters, a collision among 300 ids has
  a probability of about 1 in 100,000. A collision can only hide a change, never invent one.

## Evidence

- `code_intel/tests/test_pr_since.py`, 11 tests:
  - the state round-trips through the comment and does not render;
  - new / fixed / still open;
  - added and dropped symbols, callers and dependents;
  - the same commit;
  - a crashed run and a cut list never count a finding as fixed;
  - a list over the cap is not compared;
  - the line sits under the title;
  - a real second push on a two-commit repository names the symbol it added (`bulk_price`) and counts the one it
    dropped, with exactly one comment listing per run;
  - `--previous` for a dry run.
- Six mutants each fail a test:
  - ignore the "not shown" note;
  - list the comments twice;
  - drop the same-commit label;
  - stay silent when findings were not compared;
  - never count dropped symbols;
  - claim "no change" for a list that was not compared.
- Cost: the line adds at most a few milliseconds to a push, and no API request. `python eval/perf/since_line.py` times
  writing, reading and comparing the state; two runs, each the median of 50, on a shared machine under heavy load
  (load average about 20), so the times vary between runs:
  - 0.20 and 0.29 ms for a 40-symbol pull request, with a 1.6 KB state line;
  - 0.90 and 2.15 ms at the 300-entry cap, with an 8.2 KB state line.

## Consequences

- The first push after this ships shows no line, because the earlier comment has no state. Every push after that
  does.
- The state is public, like the comment. It holds hashes of names that the comment already shows and finding ids that
  the review already hides in its comments.
- Changing what the state holds needs a version bump. An older or unreadable state means no line, never a wrong one.
- The thread marks ([0027](0027-fixed-findings-resolve-their-threads.md)) and the comment's state both describe
  findings. Both ask `review_post.checks_complete` whether a missing finding counts as fixed, so they cannot disagree
  on that.
