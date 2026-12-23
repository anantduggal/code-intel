# Pointing the server at a graph and its repository

`code-intel serve` (HTTP) and the stdio server (`python -P -m code_intel.mcp.server`) find their graph and the repository
it was built from as follows.

## The graph: `--db` or `CODE_INTEL_DB`

| How | Example |
|---|---|
| flag | `code-intel serve --db /data/shop/.code-intel/graph.db` |
| environment | `CODE_INTEL_DB=/data/shop/.code-intel/graph.db python -P -m code_intel.mcp.server` |
| default | the graph of `--repo` or `CODE_INTEL_REPO`, else the one of the repository you stand in |

The flag wins over the environment variable. The commands find their graph the same way, and read `CODE_INTEL_REPO`, too, as if you
stood in that repository; `build`, `setup`, `docs` and `synthesize`, which write, go by the folder you stand in.

A graph says which repository it is of. One of another project in this repository's place is not answered from: the server and the
commands stop, name both and say what to type. `--repo OTHER` says that the other one is meant.

## The repository: `--repo`, `CODE_INTEL_REPO` or the build manifest

Tools that run git (`detect_changes`, change-coupling look-ups) or read source files need the repository on disk.
The server picks, in order:

1. `--repo PATH` (`serve` and the stdio server) or `CODE_INTEL_REPO`;
2. the repository root recorded at build time in `manifest.json` next to the graph, if that folder still exists
   (builds record `repo_root`, and `frontend_root` when `--frontend` was given);
3. the folder above the graph's folder (the `<repo>/.code-intel/graph.db` layout).

So a graph stored outside its repository (say `/data/shop-graph/graph.db`) still finds its repository without any
flag, as long as the repository hasn't moved since the build. If it has moved, pass `--repo`.

## Packaging

The wheel ships the `code_intel`, `pipeline` and `search` packages. It leaves out the test suite and the explorer's
frontend sources (`code_intel/explorer/frontend`); the built assets in `code_intel/explorer/static` stay in.
