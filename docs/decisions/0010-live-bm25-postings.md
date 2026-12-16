# 0010. Store term counts and score the live documents

**Status:** Accepted for the default index writer in `cc2ae93`. Supersedes the on-disk format in [0002](0002-bm25s.md) while retaining its scoring rule. Shared lookups landed in `b341218`.

## Context

Suppose a new method mentions `checkout`. An unchanged method containing that word can now have a different
BM25 score. The word appears in more documents, the corpus has grown and the average document length may
have changed. Replacing only the new method's precomputed score leaves old scores stale.

## Decision

Store a posting for each term and document pair. A posting records the document's local row and the number
of occurrences. The default writer stores immutable arrays in `bm25_index.parts/` and, when source roots
are available, `bm25_body.parts/`. The JSON headers map document IDs to current rows in fresh-build order.

When the caller supplies a change list, reuse unchanged rows. A changed document gets a new posting only
if its rendered text changed. A deleted or replaced row loses its mapping. Queries ignore unmapped rows
when computing term frequency across documents, average length and scores. This also keeps deleted names
out of matched-term explanations.

A result lookup maps each document ID back to its row. Metadata and body indexes may share this lookup
only if every ID matches in order. The lists `[a, b]` and `[b, a]` have the same length but assign different
documents to row zero.

## Alternatives

- **Keep the previous score matrix and update only edited documents.** Corpus-wide weights change even for
  unchanged documents. Recomputing every score would undo much of the benefit of a small edit.
- **Score each segment independently.** A rare word in one segment can be common across the corpus.
  Independent weights make the order depend on edit history.
- **Scan every hit to explain a small result list.** Common terms can match much of the repository. A shared
  reverse lookup preserves the existing vectorized membership check while avoiding two maps on first use.

## Evidence

With the `cc2ae93` writer on `21c89f5`, a simulated edit to the `Context` class in Click 8.1.8 marked all
130 metadata documents from its file for inspection. Only one changed. Across ten alternating pairs the
median metadata write took **14.09 ms** for all 1,371 documents and **4.94 ms** for an update. The ranges
were 11.64–28.94 ms and 1.77–18.91 ms on a shared host. For each of ten queries per mode per trial, the
top results (up to ten IDs) matched a fresh bm25s index in order. The maximum absolute score difference was zero.

The one-file comparison below isolates the metadata writer.
It excludes parsing, the body index, other files written by the build and the time to serve a query.

### Reproduce the one-file comparison

Start with the metadata produced by a public Click build. Append a distinctive word to the rendered
class description to simulate one edit.
All symbols in the same file are candidates for regeneration. Time only the writer. Each trial creates an
independent base, alternates the measurement order, then checks both results against a fresh bm25s index.
Use the locked project environment with embedding credentials unset.

```sh
work=$(mktemp -d)
git clone -q --branch 8.1.8 https://github.com/pallets/click.git "$work/click"
mkdir "$work/state"
uv run code-intel build --repo "$work/click" --db "$work/state/graph.db"
PYTHONHASHSEED=0 uv run python - "$work/state" <<'PY'
import json, statistics, sys, tempfile, time
from pathlib import Path
from search.bm25 import BM25Index, build_bm25_index
from search.segments import write_segments

base = json.loads((Path(sys.argv[1]) / "text_representations.json").read_text())
dirty = frozenset(key for key in base if key.startswith("src/click/core.py:"))
target = "src/click/core.py:Context:Class"
edited = {**base, target: base[target] + " basketLookup"}
queries = "Context command option group Argument parse format click test basketLookup".split()
oracle = build_bm25_index(edited)
times = {"full": [], "delta": []}
for trial in range(10):
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        write_segments(root / "delta.json", base, incremental=False)
        for mode in (list(times) if trial % 2 == 0 else reversed(times)):
            path = root / (mode + ".json")
            start = time.perf_counter()
            count = write_segments(path, edited, incremental=mode == "delta", dirty=dirty)
            times[mode].append(1000 * (time.perf_counter() - start))
            assert count == (1 if mode == "delta" else len(edited))
            result = BM25Index.load(path)
            assert result.doc_ids == oracle.doc_ids
            for query in queries:
                assert result.search(query, 10) == oracle.search(query, 10)
print(len(base), len(dirty))
for mode, values in times.items():
    print(mode, statistics.median(values), min(values), max(values))
PY
```

The first line gives the number of documents in the index and in the edited file. The following lines give
the median, minimum and maximum elapsed milliseconds for each mode.

### Regression tests and server startup

The regression test compares filtered and unfiltered rankings with a fresh bm25s index after
deletions, insertions, reordered documents and compaction. It checks ordered IDs separately from score
tolerance. The body-only test verifies that a source edit can change scores without rereading untouched files.

```sh
uv run python -m pytest -q code_intel/tests/test_segmented_search.py code_intel/tests/test_storage_writers.py
```

The [search probe](../perf.md) measures startup separately from the first compound search. Across three
alternating fresh processes per version on the same Django 5.1.4 index, the median first `QuerySet` search
fell from 12.09 ms (10.98–18.37) to 3.27 ms (2.43–5.93). Median server startup rose from 994 to 1,051 ms.
This small sample measures the first call after startup. It cannot establish a reduction in total startup
plus query time. Use a new directory for each sample.

```sh
mkdir "$OUT"
uv run python eval/perf/probe.py "$STATE/graph.db" QuerySet "$OUT"
cat "$OUT/query.json"
```

## Consequences

The reader still accepts bm25s matrices and the older JSON inverted index. A tokenizer change, a missing
part or the segment limit forces regeneration. The writer still rewrites snippet and symbol sidecars.
Preparing a lookup at startup costs time even if the server never receives a compound search.
