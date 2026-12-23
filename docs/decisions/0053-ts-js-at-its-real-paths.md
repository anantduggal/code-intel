# 0053. A repository's TypeScript/JavaScript is built at its real paths

**Status:** Accepted

## Context

`build --repo R` built every language of R except TypeScript/JavaScript. TS/JS came only from `--frontend PATH`, a
second repository whose files sat under `frontend/` in the graph. A TS/JS repository, or a Python repository with
a TS/JS web app inside it, gave a graph without its TS/JS. To get it, callers had to know the workaround
`--repo EMPTY_STUB --frontend R`, and then map every path back from `frontend/<p>` to `<p>`.

The TS stages (walk, parse, import resolution, call tracing) and the API-client mapper read TS/JS under
`frontend/`. Their code spells that prefix out in about forty places.

## Decision

`build --repo R` builds R's TS/JS when R tracks any that the TS walk keeps (so not only `.d.ts` declarations or
minified bundles) and the `typescript` plug-in is on. The graph holds it at its real
paths, like every other language.

1. The TS stages build R's TS/JS under `frontend/`, alone, in a graph of their own. The other languages are built
   in another graph.
2. The TS graph moves to real paths: `frontend/<p>` becomes `<p>` in paths, ids and qualified names. The `frontend`
   root folder goes away. The move is the one a `[[repos]]` build uses to put a repository under its mount
   (decision 0052).
3. The two graphs join. A folder both walks made (`src/`) becomes one node, with one CONTAINS edge per child.
4. API calls are mapped on a graph of the routes, then join at their real paths.
5. Every later stage (entry points, heritage, types, communities, processes, dead code, coupling) runs on real paths.

Because the TS graph is built alone, every `frontend/` path in it is a TS/JS path. A real top-level `frontend/`
folder of R (`frontend/tools.py`) stays where it is. A `[[repos]]` entry builds its TS/JS the same way, so the
refusal of such a folder there is gone.

`--frontend` keeps its layout and prints a deprecation warning. A repository without TS/JS builds exactly as
before.

## Alternatives

- **Make the TS stages read any prefix.** Changing about forty spelled-out `frontend/` prefixes in five modules that
  other work is changing too. That is the end state. This record's move keeps those modules as they are until then.
- **Build TS/JS together with the other languages under `frontend/`, then move it.** A real `frontend/` folder and
  the TS layout would share paths and folder ids, and once built they could not be told apart.
- **Keep the workaround and document it.** Every caller would have to learn it, and every path would still be off by
  `frontend/`.

## Evidence

- TanStack query v5.62.0, zustand v5.0.3 and jotai v2.10.0, each built twice: `code-intel build --repo R`, and the
  workaround `code-intel build --repo STUB --frontend R`, where STUB is a git repository holding one empty `keep.py`.
  `frontend/` was dropped from the workaround's node ids, file paths, qualified names and edge ends, then node ids
  per kind, edges per type and every attribute of the nodes both have were compared. No node or edge of the
  workaround is missing, and the counts match: Functions 441 / 42 / 97, Methods 227 / 0 / 5, Classes 52 / 0 / 2,
  Components 271 / 15 / 73, CALLS 2,595 / 51 / 199. The only extra nodes are R's other files, as File and Folder
  nodes. On shared nodes only two metadata keys differ: `repo: fe`, which TS/JS at real paths does not carry, and
  `dead_evidence`, whose text quotes a path. Community `directories` name real paths.
  `test_the_same_symbols_and_calls_as_the_deprecated_layout` makes the same comparison on a fixture.
- click, rich: no TS/JS, and the graphs are identical (`graph_diff --attrs`). code-intel: every node and edge of the
  earlier build is still there. What it adds sits in its explorer's TS/JS files.
- Spec tests: `code_intel/tests/test_ts_real_paths.py`.

## Consequences

- Graph paths are repository paths for every language, so diffs, gold file lists and source reads need no mapping.
- `code-intel review` builds its two snapshots the same way (`pipeline.ts_real_paths.ts_source`, one function for both),
  so a review of a TS/JS repository has its TS/JS. Before, its base graph of a two-file TS repository was empty. The
  other readers (the PR overlay, serve, docs, tests_for) read graphs that `build` or `review` made.
- `--incremental` in a repository with TS/JS stays incremental for Python changes. Its file sync re-walks the TS/JS
  skeleton at real paths. A changed TS/JS file rebuilds in full, as Go, Rust and Java changes do, because the
  incremental TS steps still read `frontend/`. The manifest records the layout (`ts_at_real_paths`), so a build that
  leaves TS/JS out never reuses a graph that has it.
  *Amended 2026-12-22:* a changed TS/JS file is incremental too. The update takes the TS/JS out of the graph, puts it under
  `frontend/`, parses and links the changed files and those that import them, and puts the result back at the real paths.
- Finding whether a repository tracks TS/JS lists its files. An incremental build with nothing to do never asks: the
  same commit and a clean worktree mean the same files. It stays as fast as before (one `git ls-files` less, 18 ms).
- Paths under `frontend/` belong to the `--frontend` repository only when a build has one. That includes the
  uncommitted edits a graph records, which the next incremental build reads again.
- A Python project that tracks hand-written `.js` files (static scripts) gets them in its graph. An `exclude` pattern
  leaves them out. Minified bundles stay out, as the TS walk leaves them out everywhere: one that is its only JS gives
  no TS/JS to build (`TsSource.walks`, one rule for the build and the docs grader).
- The docs grader (`eval/docs_facts.py`), which checks the code map's file counts against git, counts TS/JS files as
  the build indexes them.
- TS/JS at real paths carries no `repo: fe` marker. The MCP tools' `scope` puts it with `be`, the repository's own
  side.
- Feature flags are detected only with `--frontend`: they pair a fixed flag file in each of the two repositories.
- **Rebuild trigger.** A `build --repo` graph from before this change is never kept: the build's inputs digest gains
  `ts:own`. A `--frontend` graph that still holds minified bundles, which the TS walk now leaves out, is rebuilt by
  the next `pipeline.GRAPH_FORMAT` bump: 3 (typed receivers, the same day) came after this change.
