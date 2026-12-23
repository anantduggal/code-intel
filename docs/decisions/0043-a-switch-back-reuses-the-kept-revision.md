# 0043. A switch back to a built commit publishes its kept revision again

**Status:** Accepted.

## Context

A build publishes each graph as a new revision and keeps the newest three (decision 0040). Developers switch
branches back and forth: from a feature branch to main to review something, then back again. Each switch moved HEAD
to a commit that one of the kept revisions was built for. The incremental build did not know that. It diffed the
published revision against HEAD and rebuilt the difference: 50 commits apart on click, a median of 2.47 s per
switch. On large repos the switch either re-analysed thousands of files or fell back to a full build.

## Decision

Before anything is locked or staged, `build --incremental` asks which stored graph, if any, already is its result.
It checks the published one first, then the other kept revisions, newest first. Each is held to the no-op rule:
- the same commit(s);
- the same inputs digest (tool version, config file, patterns and options);
- a clean working tree, now and when that revision was built.

If the published graph matches, nothing happens, as before. If a kept revision matches, CURRENT is pointed at it
again, under the build lock and only if it still exists. It keeps its name, so servers reload as for any publish.
`--profile` reports mode `reuse`. The update record is written with `update: false`, because that commit's
commit → queryable lag was measured when it was first built. A full build (`build` without `--incremental`) never
reuses.

## Alternatives

- **Rebuild incrementally from the published revision** (before): correct, but it redoes work whose result is on disk.
- **A per-file content cache:** it makes a switch to a commit never built before cheaper too, and it is planned
  separately. For a switch back to a commit built before, it would still rebuild the graph-global stages and write a
  new database. Pointing CURRENT at the kept revision does neither.
- **Keep more revisions** so more switches hit: each revision holds a database (83 MB on Django). The retention count
  is unchanged here; it can be raised on its own.

## Evidence

- click, two commits 50 apart, both built, three round trips (six switches): the median switch build took 2.47 s
  before and 0.32 s after, about the startup cost of a no-op.
- Spec tests:
  - switching back and forth publishes each kept revision again and builds nothing;
  - the reused graph equals a fresh full build of that commit on every stored column;
  - other inputs (a different `--exclude`) or an uncommitted edit never reuse a kept revision.

## Consequences

- `build --json` reports such a build with mode `reuse` and the revision published again, next to `full`,
  `incremental` and `current` (the same name `--profile` gives it), so a script can tell a switch back from a build.
- CURRENT can name an older revision than the newest one in `graphs/`. GC already never removes CURRENT and keeps the
  newest three by name, so a reused revision stays until it is neither current nor among the three newest.
- A reuse relies on the same assumption as the no-op: equal commits, inputs and a clean tree mean an equal graph
  (decision 0041). Untracked files are not scanned in either case.
- **Since 2026-12-23** the files are compared by content, so the tree need not be clean: uncommitted edits that a kept revision
  was built from find it again, and other ones never do.
