# 0052. Several repositories: each is built alone, then merged under its mount

**Status:** Accepted

## Context

`.code-intel.toml` could already list several `[[repos]]`, but `build` refused more than one. The only way to
put two repositories in one graph was `--repo` plus `--frontend`, a fixed pair: one repository's files at the root,
the other's TypeScript under `frontend/`. A team with an API, a web app and a Go service had no way to ask "who
calls this" across all three.

The graph's passes assume one repository root: the TS import resolver reads `package.json` and `tsconfig.json`
from it, coupling runs `git log` there, and dead code reads the repository's allowlist from it.

## Decision

- Each `[[repos]]` entry is built **on its own**, in the single-repository layout: its languages, entry points,
  API clients, heritage, types, dead code and coupling, all with that repository as the root.
- **API calls link across repositories.** Every repository stops after entry points, which find the routes it
  serves; then the TS/JS API calls of each one are mapped against the routes of all of them. A call in `web` to a
  route `api` serves gets its CALLS_ENDPOINT edge, as `--frontend web` beside `--repo api` gives today.
- Its graph is then **moved under its mount** and merged (`pipeline/workspace_graph.py`). A graph path becomes
  `<mount><path in the repository>`, for every language. TypeScript loses the `frontend/` segment, so a file has one
  path pattern whatever its language.
- **Scheme ids are not moved**: `flag:…`, `endpoint:…`, `<external>:…`, `__unresolved__:…`. Equal ids from two
  repositories become one node, stamped `shared`. A folder that holds two mounts (`svc` for `svc/a/` and `svc/b/`)
  is one node, shared, too.
- **Feature flags are not detected yet.** The detector pairs one frontend with one backend through fixed flag files
  on each side; with several repositories the pairing is not defined, and per repository it would mark every
  frontend flag as missing on the backend. The build says it skipped them.
- **Refused, with a message naming the entry:** a repository outside a git work tree (files are listed with
  `git ls-files`), an unknown language, and a repository with TS/JS and a real top-level `frontend/` folder, whose
  paths the TS layout would share (list that folder as its own entry).
- Communities and processes run **once**, on the merged graph, because they describe the whole system. Dead code
  and coupling run before them, per repository; neither reads the other's output.
- Every node's `metadata.repo` is its repository's name, and the database's `repo` column reads it. A community or
  process, computed on the merged graph, takes the repository of the nodes it links, or `shared`.
- One repository (or none) in the file takes the old code path unchanged. `build` hands a file with several to
  `code_intel/workspace_build.py` in one call, so the single-repository path keeps its code.

## Alternatives

- **One walk over all roots with mount-aware passes.** Every pass that reads a root (the TS resolver, coupling,
  dead code's allowlist, the Go module reader) would need a mount table. That is a change to each plug-in, and each
  one is a chance for a regression. Building alone reuses the tested single-repository path as is.
- **Keep `frontend/` for TypeScript under the mount** (`web/frontend/src/…`). It keeps today's TS ids inside a
  mount, but the segment is an artefact of the two-repository layout, and tools that join paths to roots would
  need two rules.
- **Separate databases per repository with a federating query layer.** Cross-repository edges (flags, endpoints)
  would need a join at query time, and every tool would change.
- **Map API calls on the merged graph.** The mapper writes `frontend/` paths and reads one frontend root, so it
  would need a mount table. Mapping each repository against a graph of every repository's routes reuses it as is:
  it reads only Endpoint nodes.

## Evidence

- Each repository's slice of the merged graph, ids moved by its mount, equals its own single-repository build:
  - workspace: click 8.1.7 (Python), zustand v5.0.3 (TypeScript, `languages = ["auto"]`), go-chi v5.5.0 (Go);
  - no attribute differs on any shared node;
  - the workspace adds each mount folder and its CONTAINS edges (click 10, go-chi 14);
  - for zustand, the full walk adds 28 repository files and folders (config, CI) and their CONTAINS edges, which a
    TS-only single build (`--frontend`) does not walk, and the TS root folder takes the mount's name.
- Single-repository builds are unchanged: `graph_diff --attrs` IDENTICAL on click, go-chi and zustand, and the
  database's `repo` column has the same counts.
- `code-intel check` on the workspace: 0 violations.
- A web API call links to a route another repository serves (`test_an_api_call_links_to_the_route_another_repository_serves`).
- The first version dropped every self-edge after the move, meant for the folded TS root folder. On go-chi that
  removed 15 CALLS edges that the single build has. Now only an edge the move collapsed is dropped (test
  `test_merge_keeps_a_function_that_calls_itself`).
- Cost: one build of the three repositories used 3.0-3.1 s of user+sys CPU, against 4.8-5.2 s for the three single
  builds together (3 runs each): one process start, one database load, one search index.

## Consequences

- `where`, `callers`, `impact`, `trace` and search work across repositories with no change: they read graph ids.
- Readers that map a graph path to a file on disk or run git use the manifest's `repo_root` and the `frontend/`
  prefix: the explorer, module docs, `detect_changes`, `review`, `pr`, and the MCP `scope` filter (`fe` / `be` /
  `cross`, which matches no repository name). They still assume one repository, until they read `workspace.json`.
- Framework settings (`[frameworks]`) come from each repository's own `.code-intel.toml`, as in its single build;
  the workspace file's `[frameworks]` is not applied.
- Python and Go qualified names carry no path, so two repositories with the same module name share symbol-table
  entries (the last one wins); graph ids are unaffected.
- `--incremental` with several repositories falls back to a full build, since change detection is per repository.
- External ids are keyed by name only, so `os` in Python and in Go is one node. A language-qualified external id
  would split them.
- The per-repository stage order (entry points, API clients, heritage, types, dead code, coupling) is
  written twice, in `cli.build` and in `workspace_build`. A stage added to one must be added to the other until
  both call one function; that move touches `cli.build`, which several open branches also change.
