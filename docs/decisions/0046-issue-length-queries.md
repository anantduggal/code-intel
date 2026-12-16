# 0046. Issue-length queries rank on code bodies and the names they mention

**Status:** Accepted (`0f78b5e` to `50910d6`).
Extends [0010](0010-live-bm25-postings.md).

## Context

Agents paste whole bug reports, tracebacks and multi-sentence questions into `search`, not just names. On SWE-bench
Lite's Django tasks, scored as LocAgent's Acc@k (query: the issue text; gold: the functions the fix edits), default
search ranked worse than two plain baselines. At n=102, against BM25 over whole files at file@5 it was 0.51 vs 0.64,
and against BM25 over function bodies at func@10 it was 0.28 vs 0.37.

Three causes showed up on the first 20 tasks:
- The metadata list (name, signature, docstring) has short records, and a few of a long text's many words match them
  too easily. Alone it scored file@5 0.50 / func@10 0.20; the body list alone scored 0.75 / 0.45.
- The names an issue mentions (`QuerySet.delete()`, `ModelAdmin`, `forms/models.py`) were only words to BM25.
- Tests that repeat the issue's vocabulary ranked above the code under test.

## Decision

For a query of 20 words or more, the metadata list is left out and the body list ranks. Tests are listed after
non-test code. For any multi-word query:
- each identifier-shaped name, dotted path or `.py` path in the text is linked, when it names 1–3 non-test
  definitions spelled exactly that way. A dotted path that is a module links its file;
- the linked definitions are fused by RRF as one more list;
- so are the methods of linked classes, the definitions of linked files, and the one-hop CALLS neighbours of linked
  functions. Each list keeps body-list order.

The neighbours are stored at build time in `neighbours.npz`, a CSR over `symbols.json` positions, so search needs no
database. Text that occurs verbatim in the source keeps its literal answer, with no entity lists added. Each part
can be turned off with a `SearchEngine` field.

Following [0002](0002-bm25s.md), the speed work changes no score, and it reads the live postings of
[0010](0010-live-bm25-postings.md) as before. A distinct term is scored once and added once per occurrence, in
query order, so float32 sums match bit for bit. The length norm is computed once. Matched terms are gathered through
a slot array. The literal scan skips a file when its longest line is shorter than some piece of the query, since such
a file can't contain it.

## Alternatives

- **Hard pins for linked names**, placed at the top instead of fused: at n=20 tied at func@10 (0.50) and lost at
  file@5 (0.65 vs 0.80 fused).
- **Down-weighting the metadata list** instead of leaving it out: at n=20 (tests excluded), file@5 was 0.75 with it
  left out, 0.70 at weight 0.25 and 0.55 at weight 1.
- **Excluding tests outright:** within noise of listing them last at n=102 (file@5 0.73 vs 0.72), but it hides
  tests that an agent asking about them wants.
- **Ranking the functions of the top 3 / 5 files as one more list:** func@10 0.60 → 0.55 at n=20, so dropped.
- **EXTENDS / IMPLEMENTS neighbours:** no change at n=20, so not stored.

## Evidence

The localization numbers come from an external harness that is not in this repository yet, so they cannot be rerun
from here. Its inputs are public:
- the dataset is SWE-bench Lite as filtered by LocAgent (`czlll/SWE-bench_Lite`, the 102 Django tasks);
- the gold is each task's `edit_functions` at its base commit;
- the metric is LocAgent's Acc@k;
- the paired bootstrap uses 5,000 resamples, seed 7.

The harness built each base commit's graph, rebuilt the search indexes with this change's `write_search_indexes`, and
ran `SearchEngine.search(issue, top_k=100)` at the defaults. It reproduced the previous default's stored ranks on
20/20 tasks. A second, independent harness reproduced this decision's ranks on 102/102. The claims that can be rerun
here are the retrieval suite (`eval/retrieval/run.py --retriever engine`, unchanged on code-intel, click and rich) and
the bit-equality tests in `code_intel/tests/test_search_fast_paths.py`. Default search, tests included, n=102:

| | file@1 | file@5 | module@10 | func@5 | func@10 |
|---|---|---|---|---|---|
| previous default | 0.26 | 0.51 | 0.53 | 0.21 | 0.28 |
| these features off, current index | 0.30 | 0.60 | 0.58 | 0.27 | 0.37 |
| this decision | 0.46 | 0.72 | 0.72 | 0.49 | 0.54 |
| BM25 over files | 0.33 | 0.64 | - | - | - |
| BM25 over function bodies | 0.26 | 0.53 | 0.50 | 0.30 | 0.37 |

- Paired bootstrap (5,000 resamples) against BM25 over files, file@5: +0.09 [+0.01, +0.17], 14 wins / 5 losses.
- Against BM25 over function bodies, func@10: +0.17 [+0.09, +0.25], 19 / 2.
- The 98 tasks outside the harness's design set give file@5 0.72 and func@10 0.55.
- The neighbour list alone (measured before the module-path fix) is within noise at n=102: file@1 +0.04,
  func@5 +0.05, func@10 −0.03, every CI crossing zero. It is kept for the first ranks, which agents read.
- The retrieval suite (exact, literal, concept, scoped and nonsense queries on code-intel, click and rich) is
  unchanged.
- Speed: profiled per query on a warm engine, linking, members, neighbours and fusion take about 0.4 ms of an issue
  query. The fast paths took the 20-task p50 from 23.2 to 9.3 ms and p95 from 69.1 to 23.1 ms. On 20 snapshots,
  200 score vectors were bit-equal to the direct computation, as were 200 matched-term maps and 160 literal result
  lists.
- Building `neighbours.npz` for Django (45k symbols, 30.5k call pairs) takes 74 ms and 0.6 MB, and 5 ms to load.

## Consequences

- An index built before this change searches as before, without the neighbour list, until the next build.
- `search` results carry `entity`, `members` and `neighbours` sources, which say why a result is there.
- Issue-length behaviour depends on a word count (20), not on a classifier: a 25-word identifier list is treated as
  prose. The literal check guards pasted code.
- Within-file ranking is the next gap. At n=102, 19 of the 47 func@10 misses already have a gold file in the top 5.
