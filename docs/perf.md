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

Build wall time includes interpreter startup and shutdown. To measure readiness the driver then starts a separate interpreter, creates the MCP server and invokes its default search tool in process (the BM25 query tool on older checkouts). The first answer includes cache copy, build, startup and the first tool call. A missing query term is reported as a miss. Warm latency is the median of nine repeated calls. Check the probe log for relevance. Timing a successful search does not validate graph equality. Use `python -P -m code_intel.graph_diff BEFORE AFTER --attrs` and the build's invariant checks separately. Use `check --strict --baseline` on versions that support it.

For a single build, add `--profile /tmp/run.json` with a new output path. Stage wall times cover the CLI callback and exclude interpreter startup. RSS is the process high-water mark at each boundary, in bytes, or null on platforms without resource accounting. It is cumulative, excludes child processes and must not be summed. Failed builds still produce a partial profile. The benchmark uses the macOS or Linux resource API and disables vendor credentials for its subprocesses.

## Storage comparison

Run the drivers in separate processes. Install PyArrow and the optional LadybugDB driver only in a benchmark environment. Both native extensions register a class called Database. Loading both in one process can fail. The harness uses the existing schema and the same typed Arrow payload in both drivers. It hashes sorted row digests including relation endpoints and properties. Compare hashes, counts and query results before interpreting latency. Use only your own trusted pickle files.

```sh
python -m eval.perf.storage /tmp/current/django/full/state kuzu /tmp/kuzu-run
python -m eval.perf.storage /tmp/current/django/full/state ladybug /tmp/ladybug-run
```

Repeat with `--memory` and new output paths. Load includes schema creation, column preparation, COPY and writer close for disk databases. Lookup, neighbor expansion and count each report a cold call and a median over thirty more. Field timings isolate the cost of constructing Arrow columns from existing records. Types measure the endpoints of USES_TYPE edges. Missing fields are not evidence of free extraction. Parser cost and any quality improvement require a separate paired test.

Pass `--max-db-gib 64` to match a bounded address space and add `--buffer-mib 512` for a fixed pool. Omitting both preserves the adapter's settings. Each summary records the arguments for every open. An automatic pool is a driver setting. Peak RSS includes the Python graph, table preparation and queries through the last latency sample. Virtual address space reserved for file mappings does not measure resident memory.

Store runs under `<trial>/<repo>/{kuzu,ladybug,kuzu-memory,ladybug-memory}`. Run `python eval/perf/storage_report.py <trial>` to compare. A row hash mismatch fails the report.

## Revision builds

On engines with revision support, the PR benchmark copies the active base into a separate directory per run. The seed time includes this portable copy. Local watchers with filesystem cloning may spend less time preparing a snapshot. Use `--defer` with an engine that supports `build --layer2=defer` and `build --global-only`. The probe reads the pending revision, then the harness measures the second pass in a separate process. The analytics column excludes the probe. It measures additional work, including the second publication.

Use the public Click history fixture with a revision-aware engine and strict checks.

```sh
python -m eval.perf.replay_delta /path/to/click-hist /tmp/new-replay -n 8
```

This follows the integration gate's revision range, including merged history. A full build at the base seeds the run. Each new commit gets an incremental update and a clean rebuild. Checks cover the graph attributes, strict invariants, all stored rows, the relationship counter and top-ten results with scores on both BM25 indexes. A fallback can still produce an identical graph. Inspect each incremental log to see whether a bulk reload was necessary.

## Storage and serving

The DB writer expects a private, closed, normalized snapshot with a fresh writer per revision. It replaces large updates and recursive detaches in bulk. A smaller update deletes incident relationships once before replacing endpoints. The final relationship count must agree with the normalized graph. The storage delta must include every change to serialized attributes.

The lexical indexes store raw frequencies in immutable segments. A revision records the live row of each document in fresh-build order. Reranking uses only live rows for document counts, average length and IDF. Compaction bounds the chain at 16 segments. Incremental callers must mark body edits, owner classes, changed caller and callee headers and community renames dirty. The JSON snippet and symbol files are still written in full.

Each server instance owns an identifier cache. Reload by creating a server for the new immutable revision. Literal queries read the checkout and bypass the cache. Graph shortcuts store process membership and bounded depth-three impact results for highly referenced functions and methods. Missing shortcuts fall back to ordinary graph queries.

For the production loader run `python -m eval.perf.bulk_copy STATE NEW_DIRECTORY --rows 1000000`. Compare with `--rows 65536`, optionally adding `--buffer-mib 256` to both. Run in fresh processes and alternate order. Timings exclude deserialization and schema creation. Stored-row verification happens after the RSS sample.
