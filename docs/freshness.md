# Always-fresh graphs

code-intel keeps the graph current as the code changes, without blocking the agents and servers that read it.

## Build, publish, serve

`code-intel build [--incremental]` is the only writer. Each build writes a new **revision** and publishes it atomically:

```
.code-intel/
  CURRENT                    # {"rev", "sha", "published_at", "layer2"?}, replaced atomically
  graphs/<rev>/              # graph.db, graph.pickle, manifest.json, search indexes
  graphs/.staging-*/         # a build in progress (never read)
  build.lock                 # one build at a time
  freshness.jsonl            # one record per publish (see "Freshness SLO")
```

- `<rev>` is `<UTC timestamp>-<commit sha12>`. The 3 newest revisions are kept, and CURRENT is never removed.
- A build that fails publishes nothing, and the previous revision stays current.
- A second build while one is running exits with code **3** ("another build is running"). A post-merge hook or a watcher can treat that as "already catching up".
- Servers (`code-intel serve`, and the stdio server `python -P -m code_intel.mcp.server`) open the graph read-only, so builds never wait for them.
- Any code that reads a graph goes through `resolve_graph()` / `graph_dir()` (`code_intel/freshness/revisions.py`), never `Path(db).parent`.

Why revisions and a pointer, and what lost: [decision 0040](decisions/0040-published-graph-revisions.md).
- Each server checks CURRENT on every request, and every 50 ms on a watcher thread; each check costs one `stat` (about 5 µs). When CURRENT has moved, the server loads the new revision and swaps it in. The watcher usually does this before any request asks, so the first answer after a build does not pay the load. A request that arrives while the load runs waits for it and gets the new revision's answer. Requests already running finish on the revision they started with. No restart is needed.
- A state directory from before revisions (files directly in `.code-intel/`) is read as it is, and the first build migrates it.
- `--db FOLDER/graph.db` keeps its state in that folder. Any other name has a state directory of its own beside it (`one.db.code-intel/` for `one.db`), so a folder can hold the graphs of several projects.

## Incremental builds

`--incremental` reuses the stored graph and re-reads only what changed since it was built:

- files changed between the graph's commit and HEAD;
- **uncommitted edits**: files that differ from HEAD now, and files that differed when the stored graph was built, because the graph holds those edits. A full build reads the working tree, and so does an incremental one;
- the files that depend on them (importers, callers, subclasses, type users).

The result equals a full build of the same tree, column for column. `code-intel check --db INC --baseline FULL --strict` checks that, and so do the differential test and the real-history replays. When nothing changed (same commit, same tool version and configuration, and every file as the last build read it, committed or not), the build returns at once and touches nothing.

Why the contract covers every stored column, Layer 2 and uncommitted edits: [decision 0041](decisions/0041-incremental-equals-full-on-every-stored-column.md).

A switch back to a commit built before, or an edit undone, costs no build: `build --incremental` points CURRENT at the kept revision built for that commit, these inputs and these files ([decision 0043](decisions/0043-a-switch-back-reuses-the-kept-revision.md)).

## Freshness SLO

```
code-intel status [--repo .] [--db .code-intel/graph.db] [--json] [--max-lag SECONDS]
```

`code-intel status` shows:
- the published revision against HEAD;
- how many commits behind it is, and how long the oldest commit missing from the graph has waited;
- the Layer-2 state (`complete` or `pending`);
- whether a build is running;
- the p50/p95 build time over the last 20 updates, and for those that brought a new commit, the p50/p95 time from the
  moment the commit reached this checkout (by a commit, pull, switch or clone, as git's log of HEAD has it) until the
  graph had it. An edit without a commit has a build time only. The first build of a state directory is not an update,
  so it is logged but not counted.

Exit codes: **1** when there is no graph, and **4** with `--max-lag` when the graph is behind for longer than that. CI jobs and monitors can enforce the SLO with them.
