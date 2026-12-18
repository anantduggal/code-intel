# 0087. Derive the review head from the base snapshot

**Status:** Proposed. Extends [0030](0030-review-on-two-snapshots.md).

## Context

Review needs both sides of the change at the same time. The old default could run two
full builds even when the only difference was one function body. A cache keyed by
tree ID helps on a repeat review, but a new push changes that key.

## Decision

Read an exact snapshot first. To fill a missing base, visit reachable Git parents in
order of distance. At a merge, try the first parent first at the same distance.
A sibling branch cannot seed a missing base. An unreadable snapshot is a miss.
Only caches produced by the same graph code qualify.

For a missing head, apply the diff to a private copy of the base. The CLI and review
share source invalidation, parsing and resolution. A changed declaration can affect
unchanged consumers. Reuse their syntax and recompute their bindings. Recreate route
registrations together because unrelated files can declare the same route ID.
Recompute dead code on the resulting graph. Preserve repeated calls and their order
in capped evidence. Publish only completed commit snapshots, using atomic replacement.

## Alternatives

Two independent workers can reduce elapsed time for a cold pair when spare cores
and memory are available. They still analyze both sides. Keep this mode available
for comparison. Reusing a CLI database would lose distinct calls between the same
caller and callee. Review needs the source lines of those calls.

## Evidence

The regression cases in `code_intel/tests/test_review_refresh.py` compare the updated
graph with independent builds, including attributes, repeated edges, caller order
and type dependencies. They exercise a missing base, a second edit, an unrelated
branch, an unreadable snapshot and untracked worktree files. The report comparison
in `test_review_pair.py` checks whether worker and sequential modes agree.

## Consequences

Review still exports committed trees for checks that read source. The first
compatible snapshot costs a full build. Changes outside the supported Python path,
configuration changes and edits exceeding the parse budget can also require one.
The verbose log explains each full build. A working tree never enters the cache.
