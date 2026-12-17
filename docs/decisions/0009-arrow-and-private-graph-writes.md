# 0009. Load typed Arrow tables and edit only private graph copies

**Status:** Accepted for the Kuzu writer in `cc2ae93`. Extends [0001](0001-kuzu-and-the-graphstore-seam.md).
The GraphStore interface remains proposed.

## Context

A one-file change can replace a method while leaving its callers untouched. Removing the method also removes
their incoming edges. Recreating only the changed rows would lose those callers. Rebuilding the entire database
preserves them, but issuing many small loads makes that expensive.

## Decision

Use typed Arrow columns for a full load. Load nodes before relationships. Each table uses a single `COPY` up
to the row limit in `code_intel/db.py`. Explicit column types preserve nulls even when an entire batch lacks
a field. For repeated edges with the same source, target and type, keep the highest confidence and the first
row on a tie. Skip edges with missing endpoints.

For a small change, `KuzuAdapter.apply_delta` expects a private copy of the matching base database, a fresh
writer and a normalized target graph. For up to 16 inserts or updates without deletions, use parameterized
`MERGE` by node ID and by relationship triple. Set all stored fields, including nulls. This preserves callers
and recursive edges without scanning the target graph to reconstruct them. Each operation requires a round
trip, so the row limit bounds that cost even if one file accounts for many changes. Check this bound
before counting files. A file count alone would scan every node on a one-row edit.

For edits with deletions or more rows, delete incident relationships once, then remove the old nodes. Restore
every relationship touching a replacement from the target graph, including relationships whose source was
unchanged. Both paths check the final relationship count. Discard staging if the write fails.

Existing databases of up to 1 GiB, opened read-only, get a buffer pool of four times the file size with a 512 MiB
minimum. This limits startup work when a small graph opens on a host with a lot of RAM. An empty database gives no
estimate of the incoming bulk load, so new and larger databases retain Kuzu's default sizing.

*Amended 2026-12-17:* the bound applies to readers only; every writer keeps Kuzu's default sizing. A writer may
reload whole tables (a broad delta) or bulk-load the graph again (the fallback), so its working set is unknown at
open, like a new database's. With the bound on writers, the incremental build of VS Code failed with "Buffer manager
exception: ... buffer pool is full" at every measured step and then failed its fallback as well; on click it failed at 1
step of 40. With writers unbounded, 20 VS Code steps matched a full build on every column. Readers keep the bound:
they open on every revision swap, which is the startup cost this paragraph limits.

## Alternatives

- **Detach all replaced nodes in one operation.** Kuzu 0.11.3 can overcount relationships when
  `DETACH DELETE` removes both endpoints. Two changed methods that call each other can trigger this even without a recursive call.
- **Reuse one open writer across revisions.** Repeated delete and append cycles exposed a native lock failure.
  A private copy protects readers. Reopening the writer also isolates the next update from the previous handle.
- **Always apply a delta.** Broad changes can cost more than a bulk load. The writer reloads for missing or full
  deltas, larger edits above the file or node thresholds, a self-loop on an endpoint about to be deleted, or count drift.

## Evidence

The production loader in `cc2ae93` was tested on a fixed Django 5.1.4 graph. Increasing the row limit
from 65,536 to 1,000,000 reduced relationship copies from three to one. The node table fit in one copy
throughout. Median load time fell from **2.025 s to 1.264 s** with automatic buffer sizing. Three fresh
processes per setting took 1.876–2.323 s and 1.246–1.726 s respectively. All six databases matched the
reference after reopening and hashing every stored column, including relationship endpoints.

Use the same trusted graph directory for both runs. Repeat with new output directories. The timer excludes
deserialization, schema creation, writer close and verification.

```sh
uv run python -m eval.perf.bulk_copy "$STATE" "$OUT/small" --rows 65536
uv run python -m eval.perf.bulk_copy "$STATE" "$OUT/large" --rows 1000000
```

The bulk-copy test forces small batches and checks nullable fields, integer precision and tied
edges. Writer tests check a recursive call, two replaced endpoints and ten successive private revisions in
one process. The repeated-update test fails if a bulk reload masks a broken patch path.
`test_two_replaced_endpoints_preserve_relationship_count` checks the corrected writer against the expected
count and actual rows. It exercises the workaround without invoking the faulty detach operation.

```sh
uv run python -m pytest -q code_intel/tests/test_bulk_copy.py code_intel/tests/test_storage_writers.py
```

The [loader comparison](../perf.md#storage-and-serving) reopens each database and compares stored rows
including edge endpoints. Compare the same trusted graph and memory settings across batch sizes.

### Reproduce a small private write

Use a trusted local build of Click 8.1.8. The probe reads the build pickle and prepares the target graph
before timing. It updates the file size and adds one function and its definition edge. Each invocation uses
a new process and a separate output. Verification reopens the databases and compares every stored column.

```sh
work=$(mktemp -d)
git clone -q --branch 8.1.8 --depth 1 https://github.com/pallets/click "$work/click"
python -m code_intel.cli build --repo "$work/click" --db "$work/base/graph.db"
python -m eval.perf.storage_delta "$work/base" src/click/__init__.py "$work/full" --full
python -m eval.perf.storage_delta "$work/base" src/click/__init__.py "$work/edit" --verify "$work/full"
```

The timer includes the private copy, database open, write and close. Search, parsing, revision publication
and server startup are separate costs. The probe also reports whether the writer selected a patch.

## Consequences

A larger batch saves repeated calls into Kuzu but holds more column data at once. The writer releases each
table after its synchronous copy. A matching count can still hide a missing caller paired with a spurious
edge, so the correctness check also compares stored fields. A revision publisher must supply the private
snapshot and exact changes before a build can use this path.
