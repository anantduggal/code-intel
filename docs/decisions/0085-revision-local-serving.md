# 0085. Serve symbol queries from the open revision

**Status:** Proposed. Extends [0001](0001-kuzu-and-the-graphstore-seam.md) for read-only MCP servers.

## Context

A request for callers needs a symbol lookup and a walk through its incoming calls.
Context also visits outgoing edges, parent classes and community peers. Impact repeats
a traversal for every hop. Running each lookup through Cypher adds latency even when
all the rows already fit in memory.

## Decision

When registering tools for an immutable revision, scan its Kuzu nodes and relationships
into Arrow. Assign each node a dense index. Store edges twice, grouped once by source and
once by destination. Each node's range in these arrays is its adjacency list. Map IDs to
indexes eagerly and decode the remaining node fields on first access.

A query uses the graph, symbol index and text index captured by the same tool registration.
Registering the next revision creates a new set. A running request keeps its original data.
The Cypher tool still uses the database. Mutable connections and failed projections keep
the database query path.

The two readers use the same traversal, confidence weights, scope rules and formatters.
For compact context, count peers only up to the displayed limit. Expanded context still
orders the peers by location before applying that limit.

## Alternatives

- **Deserialize the build cache.** Opening an index should never execute a pickle supplied by a checkout.
  The database already represents the stored rows after normalization.
- **Persist another graph file.** A second file can shorten startup, but adds another write and
  another artifact to invalidate on every incremental build. Scanning once also works on existing indexes.
- **Use database offsets directly as indexes.** Deleting nodes can leave gaps, and row order can
  change between scans. Map both endpoints through the node scan for this revision.
- **Convert every row to a Python object on startup.** Most symbols go untouched in a session.
  Keep strings in Arrow until needed. Read fixed-width numeric buffers directly because the
  initial conversion through NumPy imported pandas on the benchmark host.

## Evidence

The original Kuzu reader and the snapshot produced identical rendered text for 450 context
requests and 450 impact requests (250 mixed, 100 test and 100 class seeds). The separate MCP
probe compared SHA-256 of all 1,450 responses per trial with the original reader. All matched.

Times below are milliseconds inside the server process. Each value is the median of three
within-run percentiles, alternating which server ran first. Search and Cypher are controls.
The shared host and the small number of trials limit conclusions about startup and RSS.

| MCP tool | Calls per run | Kuzu p50 | Snapshot p50 | Kuzu p95 | Snapshot p95 |
|---|---:|---:|---:|---:|---:|
| context | 450 | 19.547 | 0.048 | 27.914 | 0.854 |
| callers | 450 | 2.143 | 0.009 | 5.341 | 0.197 |
| impact | 250 | 5.539 | 0.023 | 65.499 | 1.669 |
| search | 200 | 1.430 | 1.067 | 3.773 | 3.060 |
| cypher | 50 | 0.646 | 0.625 | 1.173 | 0.972 |

Server open took 385.2 (319.9–430.6) ms with Kuzu and 560.0 (525.0–1009.0) ms with the snapshot. Process peak RSS was 394.1 (390.3–532.7) MiB and 514.2 (455.0–514.6) MiB respectively. Parentheses give the observed ranges.

Use a trusted Django build directory with its original graph.pickle. Only the offline seed
generator deserializes it. The serving code reads the database. The measured graph was built
at `f22427c` from Django `2d4add11fd57b05f7ea48e8b3e89e743c9871aa3`. For each comparison use
the same graph and the same seeds in both checkouts. Set `BASE` to a checkout of `bf88f63`
and run from the candidate checkout with its project environment active.

```sh
work=$(mktemp -d)
probe="$PWD/eval/perf/serving.py"
export PYTHONHASHSEED=0
PYTHONPATH="$PWD" python "$probe" seeds "$STATE" "$work/seeds.json"
for mode in format mcp; do
    PYTHONPATH="$BASE" python "$probe" "$mode" "$STATE" "$work/seeds.json" "$work/base-$mode.json"
    PYTHONPATH="$PWD" python "$probe" "$mode" "$STATE" "$work/seeds.json" "$work/new-$mode.json" --oracle "$work/base-$mode.json"
done
```

## Consequences

Opening a server requires two scans. During a revision change both snapshots can briefly
reside in memory. A long session can decode most nodes. Building an index requires no new
file or migration. A new relationship or changed ranking rule needs parity tests against
the database reader. Run `pytest -q code_intel/tests/test_serving_graph.py` for cycles,
scope, ties at a cutoff and deleted rows.
