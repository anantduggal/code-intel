# Always-fresh graphs

code-intel keeps the graph current as the code changes, without blocking the agents and servers that read it.

## Build, publish, serve

`code-intel build [--incremental]` is the only writer. Each build writes a new **revision** and publishes it atomically:

```
.code-intel/
  CURRENT                    # {"rev", "sha", "published_at"}, replaced atomically
  graphs/<rev>/              # graph.db, manifest.json, search indexes, and sums.json: the digests of all these
  graphs/.staging-*/         # a build in progress (never read)
  build.lock                 # one build at a time
  freshness.jsonl            # one record per publish (see "Freshness SLO")
  .gitignore                 # "*": git leaves the folder out; nothing in it is meant to be committed
```

- `<rev>` is `<UTC timestamp>-<commit sha12>`. The 3 newest revisions are kept, and CURRENT is never removed.
- A build that fails publishes nothing, and the previous revision stays current.
- A second build while one is running exits with code **3** ("another build is running"), or waits for its end with `--wait`. A post-merge hook or a watcher can treat that as "already catching up".
- Servers (`code-intel serve`, and the stdio server `python -P -m code_intel.mcp.server`) open the graph read-only, so builds never wait for them.
- Any code that reads a graph goes through `resolve_graph()` / `graph_dir()` (`code_intel/freshness/revisions.py`), never `Path(db).parent`.

Why revisions and a pointer, and what lost: [decision 0040](decisions/0040-published-graph-revisions.md).
- Each server follows what others publish, too: it checks CURRENT on every request, and every 50 ms on a watcher thread; each check costs one `stat` (about 5 µs). When CURRENT has moved, the server loads the new revision and swaps it in. The watcher usually does this before any request asks, so the first answer after a build does not pay the load. A request that arrives while the load runs waits for it and gets the new revision's answer. Requests already running finish on the revision they started with. No restart is needed.
- A state directory from before revisions (files directly in `.code-intel/`) is read as it is, and the first build migrates it.
- `--db FOLDER/graph.db` keeps its state in that folder. Any other name has a state directory of its own beside it (`one.db.code-intel/` for `one.db`), so a folder can hold the graphs of several projects.

## A question brings the graph up to date

Every question of the command line (`callers`, `impact`, `where`, `dead`, `diff-impact`, `trace`, `why`, `tests-for`, `prepush`,
`docs` and the others with `--db`), every tool call and resource of a server, and every request of the explorer first compares the
graph with the files. Nothing differs: it answers. Something does, a saved
edit, another branch, a new commit: it updates the graph as `build --incremental` does, with the options of the last build, and
then answers. On the command line a line on stderr says so.

**Where nothing moved it does not even compare.** A build and a question note beside the graph what lay on the disk when it was made: git's
index, branch and settings, the folders with their names, the stamp of every file (`graphs/<rev>/seen.json`). While all of it stands as
noted, a question starts no git and opens no file for this, the first one after `code-intel build` neither. That holds for a build in a hook
of git, too, such as `code-intel build --incremental` in `post-commit` or `post-merge`. The note costs a build 0.05 to 0.2 s. A file that
changes while the build runs leaves no note, and the next question compares.

**A damaged graph is mended.** A file of the graph was cut off, written over or removed since its build: the first question after it, and
`build --incremental`, find that it is not the one that the build wrote (`graphs/<rev>/sums.json`) and take an older graph that fits and
whose files are whole, or build again. A question reads the files again for this only where their size or time is another one than the
note has, or where the database cannot be read. A search file that has its size and time still and cannot be read is not always noticed;
`build --incremental` mends that too. `docs`, `synthesize` and `check` end with an error on a database that cannot be read while its size
and time are the same; `explore` opens, and its page gets that error in place of an answer. Any other question that has to read what was
lost mends it, except where the folder of the graph may not be written. A graph from before `sums.json` counts as current until its next
build; one kept from an earlier commit is built once more when you go back to it, unless a note in the git folder names it. Where a graph
is damaged and no folder may be written, neither its own nor one of the user's, the question fails and says so.

**It waits for edits in Go, Python, TypeScript and JavaScript.** In Rust, Java, Kotlin, C and C++ an update still takes long, so after
an edit there it answers from the last build as before, and names the changed file on stderr. `code-intel build --incremental` brings
it in. In a project that has such files, it also leaves everything else that needs a build of the whole graph to the next build: a
change of `go.mod` or `pyproject.toml`, a commit in which no Go, Python, TypeScript or JavaScript changed.

- Another build runs: the question waits for it and compares again.
- A server has the update run in a process of its own and serves other requests meanwhile. Questions that wait together share one
  comparison. An update that fails is told in the answer, and no older answer is given in its place.
- No graph yet: the first question builds one, in `~/.cache/code-intel/graphs/` (or under `$XDG_CACHE_HOME`), so nothing is
  created in a project that has no `.code-intel/`. `code-intel build` makes the project's own, which is used from then on. The
  graphs of projects that are gone, such as a removed worktree, are deleted there. A server starts without a graph and lists its
  tools at once.
- A graph beside which you may not write (a read-only folder, a link that several worktrees share) is brought up to date in that
  same folder of yours, for the project you ask in. Where your home cannot be written either, it is a temporary folder.
- A project that was moved or copied with its `.code-intel/` is asked for its own files.
- A graph whose project is not on this machine has nothing to compare with, and answers as it was built; `--repo` says where the
  project is now. The same holds where git gives no answer, and for a revision that `--db` names by its own path
  (`graphs/<rev>/graph.db`), which nobody mends either.

## Incremental builds

`--incremental` reuses the stored graph and re-reads only what changed since it was built:

- files changed between the graph's commit and HEAD;
- **uncommitted edits**: files that differ from HEAD now, and files that differed when the stored graph was built, because the graph holds those edits. A full build reads the working tree, and so does an incremental one;
- the files that depend on them (importers, callers, subclasses, type users).

The result equals a full build of the same tree, column for column. `code-intel check --db INC --baseline FULL --strict` checks that, and so do the differential test and the real-history replays. When nothing changed (same commit, same tool version and configuration, and every file as the last build read it, committed or not), the build returns at once and leaves the graph as it is.

Why the contract covers every stored column, Layer 2 and uncommitted edits: [decision 0041](decisions/0041-incremental-equals-full-on-every-stored-column.md).

A switch back to a commit built before, or an edit undone, costs no build: `build --incremental` points CURRENT at the kept revision built for that commit, these inputs and these files ([decision 0043](decisions/0043-a-switch-back-reuses-the-kept-revision.md)).

## Freshness SLO

```
code-intel status [--repo .] [--db .code-intel/graph.db] [--json] [--max-lag SECONDS]
```

`code-intel status` shows:
- the published revision against HEAD;
- how many commits behind it is, and how long the oldest commit missing from the graph has waited;
- whether a build is running;
- the p50/p95 build time over the last 20 updates, and for those that brought a new commit, the p50/p95 time from the
  moment the commit reached this checkout (by a commit, pull, switch or clone, as git's log of HEAD has it) until the
  graph had it. An edit without a commit has a build time only. The first build of a state directory is not an update,
  so it is logged but not counted.

Exit codes: **1** when there is no graph, and **4** with `--max-lag` when the graph is behind for longer than that. CI jobs and monitors can enforce the SLO with them.
