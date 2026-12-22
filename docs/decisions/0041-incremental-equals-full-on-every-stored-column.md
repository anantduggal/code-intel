# 0041. An incremental build equals a full build of the same tree, on every stored column

**Status:** Accepted. Refines [0004](0004-layer-1-and-layer-2.md): it replaces 0004's Layer-2 update rule ("rerun when
a change is large enough"), and the layer split itself stands.

## Context

[0004](0004-layer-1-and-layer-2.md) made Layer 1 exact and let Layer 2 lag behind small changes. Replaying real
history showed that this contract was too loose, and that the check behind it compared too little:
- On pallets/click's last 39 commits (11 merges), an incremental chain matched a fresh full build at only 17 of 39
  commits. The causes were:
  - stale coupling after commits that touch no source file;
  - search ghosts (communities under old IDs);
  - Layer 2 skipped on small deltas;
  - orphan ExternalModule placeholders;
  - counts of edges the database drops.
- The strict check compared ids, spans and chosen attributes. It passed a real bug: `File.size_bytes` and
  `line_count` stayed stale on commits that change only YAML, docs or config (click 2e2fcd59e6, 8abb77a843).
- A full build reads the working tree; an incremental one read only `git diff old..HEAD`. Deleting a function
  without committing left 4 stale nodes.

An agent cannot tell which of its answers came from a stale part of the graph. "Exact after every build" is the
only contract it can rely on.

## Decision

- **The contract:** after `build --incremental`, the stored graph equals what a full build of the same working tree
  stores. That means every node column the database writes and every edge row under its dedupe rule (highest
  confidence, first on ties, none dangling), with metadata compared as its stored JSON text.
- **The check is exactly that:** `code-intel check --strict --baseline FULL` and `graph_diff --all-columns`
  compare `STORED_NODE_COLUMNS` (the database's column list) and the stored edge rows. The differential test
  asserts it after every step.
- **Layer 2 is recomputed in full** whenever any file changed: communities, processes and dead code, on the
  normalised, canonically ordered Layer-1 graph. Coupling is recomputed over the whole history window whenever HEAD
  moved. Deferring this work off the query path (`--layer2=defer`, with a pending mark in CURRENT) is allowed. Serving
  a patched Layer 2 as current is not.
- **The working tree is an input.** A source file is re-read when it differs from what the stored build read of it,
  committed or not ([0154](0154-an-update-compares-files-with-what-the-build-read.md)). The File/Folder skeleton is
  re-synced from a walk in every incremental build.

## Alternatives

- **Keep the attribute-level check:** cheaper to read, but it passes bugs in the columns it skips, as `size_bytes`
  showed.
- **Patch Layer 2 locally:** Leiden communities are global, so a one-file change can move members anywhere, and the
  result is a partition no full build produces. Recomputing costs about 3 s on 50k nodes.
- **Ignore uncommitted edits:** then incremental and full builds of the same tree disagree, which is the case agents
  hit right after editing.
- **Fall back to a full build whenever the tree is dirty:** correct, but agents edit constantly, so most builds
  would be full.

## Evidence

- Click history replay: the 39 commits of `git rev-list --reverse --topo-order HEAD~8..HEAD` on pallets/click (11
  merges). At each commit, an incremental chain against a fresh full build, then
  `code-intel check --db INC --baseline FULL --repo REPO --strict`:
  - 17/39 equal at the base (`d5d1d2c`);
  - 37/39 on main at `b341218` (the gate's replay; Layer 1 alone 39/39);
  - 39/39 under the every-column check with the fixes this record ships, Layer 2 included.
- The every-column check found a bug the attribute check could not see: an emptied metadata dict stored as `"{}"`
  where a full build stores NULL (a Folder whose files stopped being all dead). The fix ships with this record.
- Differential test (shop fixture): every step must pass every-column strict. The steps cover:
  - module add, delete and rename;
  - ambiguity and cascade;
  - comment-only edits;
  - coupling;
  - external types;
  - two commits with no Python change;
  - four uncommitted-edit steps (delete a function, edit more, revert, commit).

## Consequences

- Every incremental build pays for Layer 2: about 3 s on Django-sized graphs, until deferred mode lands.
- A change to what the database stores must update `STORED_NODE_COLUMNS`. The strict check then covers it with no
  further work.
- The no-op fast path (nothing changed, clean tree now and at the last build) is consistent with this contract: the
  stored graph is already what a full build would store.
