# 0040. Published graph revisions: builds write a new revision, readers follow an atomic pointer

**Status:** Accepted.

## Context

A graph must be updated on every merge while agents and servers keep reading it. With one database directory
updated in place, two things went wrong:
- **Writers waited for readers.** Kuzu allows one read-write process or many read-only ones. A running server held
  the file lock, so `code-intel build --incremental` against the served database failed with `Could not set lock on
  file`. Every refresh meant stopping every server first.
- **Readers never saw new graphs.** A server opened the database once at start and served that graph until it was
  restarted. Restarting drops connected agents' sessions.

A reader must also never see a half-written graph: the database, the pickle, the manifest and the search indexes of
one build belong together.

## Decision

- Every build writes into a private staging directory, `<state>/graphs/.staging-*`. Incremental builds seed it with
  the current revision's non-database files.
- A finished build becomes revision `graphs/<UTC timestamp>-<sha12>/` and is published by one `os.replace` of
  `<state>/CURRENT`, a small JSON file naming the revision.
- A failed build publishes nothing. One build runs at a time (`build.lock`, exit code 3 for the second). The 3
  newest revisions are kept, plus the current one.
- Readers resolve `--db <state>/graph.db` through CURRENT:
  - `resolve_graph()` gives the database path, and `graph_dir()` the directory of the other files;
  - `KuzuAdapter` resolves its path itself.
- Servers open the database read-only and `stat` CURRENT on every request.
  - When CURRENT has moved, the next request loads the new revision and swaps it in; requests already running finish
    on theirs.
  - If a load fails, the old revision stays in service and the same revision is not retried.
- A state directory from before revisions (files directly in `.code-intel/`) is read as it is. The first build
  migrates it.

## Alternatives

- **Build in place, stop servers around it:** every update interrupts agents, and a crashed build leaves a broken
  graph.
- **Swap a symlink to the revision:** a symlink swap is not atomic on every platform, symlinks are restricted on
  Windows, and readers that cache the resolved path behave inconsistently.
- **Copy the new graph over the old one on publish:** doubles the write I/O (the Django database is about 750 MB),
  and readers can still see a half-copied file.
- **Watch CURRENT with file-system events:** they are platform-specific and missed on network file systems. A `stat`
  per request costs about 5 µs.
- **Reload on a timer:** adds staleness up to the period, and work when nothing changed.

## Evidence

- Builds while servers read: two read-only reader processes held the graph during `build --incremental` on
  pallets/click (`lock_bar.py`). Before: exit 1, "Could not set lock on file". After: exit 0 in 3.77 s, the readers
  kept answering (1905 nodes), and the next request served the new revision.
- Follow cost: 4.55 µs per request while CURRENT is unchanged (100k-call loop).
- GC over 40 consecutive builds (click history replay) kept exactly 3 revisions plus CURRENT.
- `code_intel/tests/test_revision_readers.py` builds twice and runs every read command against `--db
  <state>/graph.db`: where, callers, impact, dead, diff-impact, prepush, pr, trace, span, check, status, docs, the
  agent hook, and a bare `KuzuAdapter`. Without the resolution, 12 of the 14 cases fail.

## Consequences

- Any code that reads a graph must use `resolve_graph()` / `graph_dir()`, never `Path(db).parent`. The reader test
  fails for a new command that forgets.
- Disk use is up to 4 copies of the graph until the database writers share unchanged data between revisions.
  Seeding staging by clonefile/reflink is the planned fix.
- CI caches of the state directory carry the kept revisions too.
- `code-intel status` reads CURRENT and `freshness.jsonl` (one record per publish) to report the served revision
  against HEAD, the lag, and commit-to-queryable times.
