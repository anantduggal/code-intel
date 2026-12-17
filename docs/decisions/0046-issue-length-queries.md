# 0046. Issue-length queries rank on code bodies and the names they mention

**Status:** Accepted (`0f78b5e` to `50910d6`).
Extends [0010](0010-live-bm25-postings.md).

## Context

Agents paste whole bug reports, tracebacks and multi-sentence questions into `search`, not just names. On SWE-bench
Lite's Django tasks, scored as LocAgent's Acc@k (query: the issue text; gold: the functions the fix edits), default
search ranked worse than two plain baselines. At n=102, against BM25 over whole files at file@5 it was 0.51 vs 0.64,
and against BM25 over function bodies at func@10 it was 0.28 vs 0.37 (the external harness, at decision time; not
rerunnable here, see Evidence).

Three causes showed up on the first 20 tasks (the same external harness; not rerunnable here):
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

Measured at decision time with the external harness (see Evidence), mostly on the first 20 tasks; not rerunnable here.

- **Hard pins for linked names**, placed at the top instead of fused: at n=20 tied at func@10 (0.50) and lost at
  file@5 (0.65 vs 0.80 fused).
- **Down-weighting the metadata list** instead of leaving it out: at n=20 (tests excluded), file@5 was 0.75 with it
  left out, 0.70 at weight 0.25 and 0.55 at weight 1.
- **Excluding tests outright:** within noise of listing them last at n=102 (file@5 0.73 vs 0.72), but it hides
  tests that an agent asking about them wants.
- **Ranking the functions of the top 3 / 5 files as one more list:** func@10 0.60 → 0.55 at n=20, so dropped.
- **EXTENDS / IMPLEMENTS neighbours:** no change at n=20, so not stored.

## Evidence

Re-measured 2026-12-17 with `eval/localization/run.py`. The numbers first recorded here came from an external harness;
its comparison against the previous default and plain BM25 cannot be rerun here, so the rows below replace it.

The inputs are public: SWE-bench Lite as filtered by LocAgent (`czlll/SWE-bench_Lite`; its 102 `django/django` rows,
listed in `eval/localization/django_102.txt`), the gold each task's `edit_functions` at its base commit, LocAgent's
Acc@k as the metric, tests included. Both arms search the
same indexes. "These features off" turns this decision's parts off with `SearchEngine` fields. Traceback linking
([0047](0047-traceback-frames.md)) came later and is off in both:

```
python eval/localization/run.py --tasks <czlll SWE-bench_Lite parquet> --ids eval/localization/django_102.txt \
    --repos <clones> --work <dir> --set long_query_words=1000000 --set entity_mode=off --set link_traceback=false \
    --out off.json
python eval/localization/run.py --tasks <...> --ids eval/localization/django_102.txt --repos <...> --work <dir> \
    --set link_traceback=false --out this.json --baseline off.json
```

| n=102 | file@1 | file@5 | module@10 | func@5 | func@10 |
|---|---|---|---|---|---|
| these features off | 0.30 | 0.60 | 0.58 | 0.26 | 0.37 |
| this decision | 0.46 | 0.73 | 0.73 | 0.49 | 0.54 |

- Paired (bootstrap, 5,000 resamples, seed 7; Holm across func@5 and file@5, two-sided alpha 0.05):
  - file@5 +0.13 [+0.06, +0.21], 15 tasks won, 2 lost;
  - func@5 +0.23 [+0.15, +0.31], 24 won, 1 lost;
  - both significant (Holm p = 0.0008);
  - func@10 +0.17 [+0.09, +0.25], 20 won, 3 lost.
- The neighbour list alone was within noise in the original comparison. It is kept for the first ranks, which agents
  read.
- The retrieval suite (exact, literal, concept, scoped and nonsense queries on code-intel, click and rich) is
  unchanged: `python eval/retrieval/run.py --retriever engine`.
- Speed, from a one-off profile of the first 20 Django tasks on a warm engine on one arm64 machine (no committed
  command, so not rerunnable as stated): linking, members, neighbours and fusion take about 0.4 ms of an issue query.
  The fast paths took the 20-task p50 from 23.2 to 9.3 ms and p95 from 69.1 to 23.1 ms.
- The fast paths change no score: `code_intel/tests/test_search_fast_paths.py` checks it bit for bit (scores,
  matched terms, literal hits). In the same one-off check, on 20 snapshots, 200 score vectors were bit-equal to the
  direct computation, as were 200 matched-term maps and 160 literal result lists.
- Building `neighbours.npz` for Django (45k symbols, 30.5k call pairs) took 74 ms and 0.6 MB, and 5 ms to load,
  measured once on that machine (no committed command).

## Consequences

- An index built before this change searches as before, without the neighbour list, until the next build.
- `search` results carry `entity`, `members` and `neighbours` sources, which say why a result is there.
- Issue-length behaviour depends on a word count (20), not on a classifier: a 25-word identifier list is treated as
  prose. The literal check guards pasted code.
- Within-file ranking is the next gap. At n=102, 19 of the 47 func@10 misses already have a gold file in the top 5.
