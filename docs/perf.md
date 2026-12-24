# End-to-end indexing benchmark

Use a dedicated checkout and the locked Python environment. Supply trusted local clones named as below. The driver verifies HEAD against the full commit in `bench.py`, then makes separate disposable clones for the base and each PR. It never switches or edits the input checkout.

| Directory | Upstream | Tag |
|---|---|---|
| click | pallets/click | 8.1.8 |
| rich | Textualize/rich | v13.9.4 |
| django | django/django | 5.1.4 |
| cpython | python/cpython | v3.13.1 |
| vscode | microsoft/vscode | 1.96.0 |
| terraform | hashicorp/terraform | v1.10.3 |

Use the same clone depths between runs. History depth affects coupling. Use a fresh output directory per run. Terraform needs the Go language plugin. Check `code-intel languages` before including it.

```sh
python eval/perf/bench.py --fixtures /tmp/fixtures --out /tmp/current click rich django cpython vscode
python eval/perf/bench.py --fixtures /tmp/fixtures --out /tmp/original --legacy \
  --engine /tmp/original-source --python /tmp/original-source/.venv/bin/python click rich django cpython vscode
python eval/perf/report.py /tmp/original /tmp/current
```

Each PR starts at the pinned commit and adds one function per edited file. The driver samples deterministic paths across the source tree. This measures additions, not typical PRs or the cost of checking out a PR. The frontend uses an empty backend repository. The driver times the incremental cache copy separately and reuses no mutated graph between PRs. `fallback` means the engine took the full path. Inspect the build log for the reason.

Build wall time includes interpreter startup and shutdown. To measure readiness the driver then starts a separate interpreter, creates the MCP server and invokes its default search tool in process (the BM25 query tool on older checkouts). The first answer includes cache copy, build, startup and the first tool call. A missing query term is reported as a miss. Warm latency is the median of nine repeated calls. Check the probe log for relevance. Timing a successful search does not validate graph equality. Use `uv run python -P -m code_intel.graph_diff BEFORE AFTER --attrs` and the build's invariant checks separately. Use `check --strict --baseline` on versions that support it.

For a single build, add `--profile /tmp/run.json` with a new output path. Stage wall times cover the CLI callback and exclude interpreter startup. RSS is the process high-water mark at each boundary, in bytes, or null on platforms without resource accounting. It is cumulative, excludes child processes and must not be summed. Failed builds still produce a partial profile. The benchmark uses the macOS or Linux resource API and disables vendor credentials for its subprocesses.

## Revision builds

On engines with revision support, the PR benchmark copies the active base into a separate directory per run. The seed time includes this portable copy. Local watchers with filesystem cloning may spend less time preparing a snapshot. Use `--defer` with an engine that supports `build --layer2=defer` and `build --global-only`. The probe reads the pending revision, then the harness measures the second pass in a separate process. The analytics column excludes the probe. It measures additional work, including the second publication.

Use the public Click history fixture with a revision-aware engine and strict checks.

```sh
python -m eval.perf.replay_delta /path/to/click-hist /tmp/new-replay -n 8
```

This follows the integration gate's revision range, including merged history. A full build at the base seeds the run. Each new commit gets an incremental update and a clean rebuild. Checks cover the graph attributes, strict invariants, all stored rows, the relationship counter and top-ten results with scores on both BM25 indexes. A fallback can still produce an identical graph. Inspect each incremental log to see whether a bulk reload was necessary.

## Storage and serving

The writer gets a private copy of the graph before, and a normalized graph. It changes the rows that the storage delta names, in one transaction, so the delta must name every change to a stored attribute and every link of a symbol that goes.

The lexical indexes store raw frequencies in immutable segments. A revision records the live row of each document in fresh-build order. Reranking uses only live rows for document counts, average length and IDF. Compaction bounds the chain at 16 segments. Incremental callers must mark body edits, owner classes, changed caller and callee headers and community renames dirty. The JSON snippet and symbol files are still written in full.

Each server instance owns an identifier cache. Reload by creating a server for the new immutable revision. Literal queries read the checkout and bypass the cache. Graph shortcuts store process membership and bounded depth-three impact results for highly referenced functions and methods. Missing shortcuts fall back to ordinary graph queries.
