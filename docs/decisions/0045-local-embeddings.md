# 0045. Semantic search with a local open model, cached by content

**Status:** Proposed (commit "feat(search): semantic search with a local open model"; the Django concept set has not
been scored with embeddings yet).

## Context

Without Gemini credentials, which means every default install, `search` is lexical: exact names, literal text and
two BM25 indexes. It misses code that is described rather than named. Concept recall@10 on held-out sets
(`eval/retrieval/concept_*.json`) was 0.80 on click, 0.80 on rich and 0.61 on code-intel, against a goal of 0.95. The
Gemini path needs a cloud key and network access, and those can't be requirements. A semantic index also mustn't
make `update` slow, or freshness suffers.

## Decision

- Embed the body records of non-test symbols with an open model run locally through fastembed (ONNX on CPU). Body
  records are the graph header (file, class, signature, top callers and callees), then the docstring, then the
  source, cut at 800 characters.
- The default model is `ibm-granite/granite-embedding-small-english-r2` (384 dimensions).
- Each model's semantic list is fused into the existing RRF with its own weight: 2 for granite, 1 for potion.
- The semantic list is skipped when the query occurs verbatim in the code (the literal list answers it), and when an
  identifier matches no lexical list.
- Vectors are cached by sha256 of the embedded text, plus `model:dimension:record-version`. An incremental build
  carries over the vectors of ids outside its search-dirty set without rendering them.
- The feature is opt-in by having the files: fastembed installed and the model pulled (`code-intel models pull`).
  Without them, `build` and `search` behave as before. Builds never download.

## Alternatives

- **potion-retrieval-32M** (static embeddings, ~8,000 records/s on 2 threads, about 300× faster than granite):
  hybrid hit@10 click 0.90, rich 0.90, code-intel 0.643 (no gain over BM25). It's the right choice under a
  tight build budget, but not as the default.
- **bge-small-en-v1.5:** click 0.933, rich 0.900, code-intel 0.714. It is below granite on every set, at similar
  speed.
- **jina-embeddings-v2-base-code:** click 0.967, rich 0.900. It is 3× slower than granite (8 records/s) and no better.
- **Qwen3-Embedding-0.6B:** 2.6 records/s on 2 threads, too slow to build a repo on a laptop.
- **Gemini as the only semantic path:** it needs a key and network access.
- **Embedding tests too:** 40–60% more records for no gain (code-intel improved 0.750 → 0.786 without them).
- **2,000-character records:** same quality as 800 (rich semantic hit@10 0.967 at both), and 1.6× slower.
- **Re-embedding by file mtime:** a caller's edit changes its callees' headers without touching their files, so
  the content hash is the key.
- **Fusing semantic hits for verbatim text:** click literal hit@1 fell from 1.00 to 0.725.

## Evidence

From that commit. The index comes from `code-intel build` with granite. Each score compares
`eval/retrieval/run.py --retriever engine` with the same command plus `--semantic`.

| repo | concept recall@10 | concept hit@1 | exact / literal / scoped / nonsense | query p50 |
|---|---|---|---|---|
| click | 0.800 → 1.000 | 0.533 → 0.600 | unchanged | 1.1 → 2.6 ms |
| rich | 0.800 → 0.933 | 0.467 → 0.600 | unchanged | 0.7 → 2.8 ms |
| code-intel | 0.607 → 0.786 | 0.286 → 0.393 | unchanged | 0.7 → 3.3 ms |

- n = 30 / 30 / 28 queries, so one query is ~0.033.
- Model comparison: the trial bench over the same records, at 2 threads, normal priority.
- Re-embedding (`code_intel/tests/test_local_embed.py`):
  - a rebuild with no changes embeds 0 records;
  - a one-function edit embeds 1;
  - an incremental build with a one-id dirty set renders 1 record and embeds 1;
  - another model or dimension embeds everything.

## Consequences

- With a model present, the first build costs about one second per ~22 non-test symbols on 2 threads (click: 594
  records). Under background QoS on a loaded machine, it was 2.3 records/s. Later builds embed only what changed.
- Queries cost one model call, a few ms (cached per process for repeated queries).
- At the time of this decision, fastembed needed NumPy ≥ 2.1 on Python 3.13, above the core pin. The core
  now uses NumPy 2.1 on Python 3.13. Fastembed remains a separate install.
- onnxruntime 1.32 includes Microsoft telemetry on macOS. `ORT_DISABLE_TELEMETRY=1` is set before it loads, unless
  the user has set it.
- The embedding index lives in separate files (`embedding_local.*`), so the Gemini index can't overwrite it.
