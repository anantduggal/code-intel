# Local embeddings

Semantic search with an open model that runs on your machine: no API key, and no network at build or query time.
It finds code from a description, where the words of the question don't match the words in the code. On click,
"open a file in the user's text editor" also brings up `Editor.edit` and `Editor.get_editor`, which BM25 alone
leaves out of the top 5.

The reasons behind each default, and the alternatives that lost: [decision 0045](decisions/0045-local-embeddings.md).

## Use it

With [uv](https://docs.astral.sh/uv/getting-started/installation/). `--force` replaces the installation, so name every optional part that you
want in one command. For another installation, use the command that code-intel prints when you ask for this.

```sh
uv tool install --force --python 3.13 --with 'fastembed>=0.10,<0.11' "git+https://github.com/anantduggal/code-intel"
code-intel models pull
code-intel build --repo .
code-intel serve
```

- `models pull` is needed once. It fetches the default model (~200 MB) into `~/.cache/code-intel/models`.
- `build` embeds the code's symbols after the lexical indexes.
- With `serve`, `search` is now hybrid: exact names, literals, BM25 and semantic.

`code-intel models list` shows the supported models and which ones are on disk (`--json` for scripts). Settings:

| variable | default | meaning |
|---|---|---|
| `CODE_INTEL_EMBED_MODEL` | `ibm-granite/granite-embedding-small-english-r2` | model to use; `off` disables local embeddings, for builds and for searches. A graph that has a Gemini index is then searched with Gemini, where the `embeddings` extra is installed and its credentials are set |
| `CODE_INTEL_MODEL_DIR` | `~/.cache/code-intel/models` | where model files live (fastembed cache layout) |
| `CODE_INTEL_MODEL_DOWNLOAD` | unset | `1` lets `build` download a missing model; otherwise only `models pull` does |
| `CODE_INTEL_EMBED_THREADS` | all cores | onnxruntime threads |

Without fastembed or without the model files, `build` skips this step with a one-line note that names the missing
piece (`Next: code-intel models pull`), and search stays lexical, exactly as
before.

## What is embedded, and why

- **Contextual records, not bare code.** Each record is the symbol's graph header (file, class, signature, its top
  callers and callees), then its name and docstring, then its source. The header puts a function in context the way
  a reader would see it. These are the same body records the second BM25 index uses (`search/text_repr.py`).
- **Cut at 800 characters.** Measured with granite on rich: 800 characters keeps the quality of 2,000 (semantic hit@10
  0.967 at both) and embeds in 52 s instead of 84 s. At 400 characters, code-intel drops from 0.714 to 0.500.
- **Test symbols are left out.** They are 40-60% of the records (rich 723 of 1,796; code-intel 952 of 1,659), BM25 and
  exact names still find them, and leaving them out costs nothing on the concept sets (on code-intel it helps:
  hybrid 0.750 → 0.786 at weight 1).
- **Fused with a weight of 2.** The semantic list counts twice in the rank fusion for granite. Weight 2 wins on
  click (0.933 → 1.000) and code-intel (0.786 → 0.821) and ties on rich. Each model carries its own weight
  (`search/local_embed.py` `MODELS`). Potion is best at 1.

## Freshness: only changed records are embedded again

Vectors are cached by content: the key is a hash of the exact text embedded, plus `model:dimension:record-version`.
A rebuild (or `code-intel build --incremental`) embeds only records whose text changed, so a one-function edit re-embeds that
one record (`test_local_embed.py`). A moved or renamed symbol with the same text keeps its vector. Switching model or
dimension embeds everything again, because vectors from two models can't be compared.

## What it changes

Measured with `code-intel build` (granite) and `eval/retrieval/run.py --retriever engine` vs `--semantic`:

| repo | concept recall@10 | concept hit@1 | exact / literal / scoped | query p50 / p95 |
|---|---|---|---|---|
| click | 0.800 → 1.000 | 0.533 → 0.600 | unchanged (1.0 / 1.0 / 1.0) | 1.1 → 2.6 / 3.2 → 6.5 ms |
| rich | 0.800 → 0.933 | 0.467 → 0.600 | unchanged (1.0 / 0.988 / 1.0) | 0.7 → 2.8 / 2.0 → 6.8 ms |
| code-intel | 0.607 → 0.786 | 0.286 → 0.393 | unchanged (1.0 / 0.988 / 1.0) | 0.7 → 3.3 / 2.1 → 8.6 ms |

Two cases keep the semantic list out of the fusion:
- Text that occurs verbatim in the code: a pasted error message is answered by the literal list. Fusing semantic
  hits in anyway took click literal hit@1 from 1.00 to 0.725.
- A name that no lexical list matches: it still gets "no results" instead of nearest-neighbour guesses.

## Choosing the default model

Concept hit@10 (hybrid with BM25; 30 / 30 / 28 written questions, on which the weights were chosen, `eval/retrieval/concept_*.json`), with embedding
throughput at 2 threads. These come from the model trial bench, which uses the same records and fusion. The
code-intel column is an earlier snapshot of the repo, so its numbers differ from the table above, which was
measured after this feature's own files were added.

| model | click | rich | code-intel | docs/s (2 threads) | query |
|---|---|---|---|---|---|
| BM25 only (no model) | 0.800 | 0.800 | 0.643 | — | — |
| potion-retrieval-32M (static) | 0.900 | 0.900 | 0.643 | ~8,000 | 1-2 ms |
| bge-small-en-v1.5 | 0.933 | 0.900 | 0.714 | ~20 | 12-19 ms |
| **granite-embedding-small-english-r2** (800 chars, no tests, weight 2) | **1.000** | **0.933** | **0.821** | ~25 | 9-16 ms |
| jina-embeddings-v2-base-code | 0.967 | 0.900 | — | ~8 | 24-49 ms |

Granite is the default because it is the most accurate on every set, and among the faster transformer models.
Potion is about 300× faster to build and adds nothing on code-intel, so it suits a tight build budget
(`CODE_INTEL_EMBED_MODEL=minishlab/potion-retrieval-32M`). Qwen3-Embedding-0.6B ran at 2.6 docs/s, too slow to
build on a laptop.

## Limits

- Build time grows with the number of non-test symbols: about 25 records/s on 2 threads with granite, more with all
  cores. Use potion, or `CODE_INTEL_EMBED_MODEL=off`, where build time matters more than concept search.
- Telemetry: onnxruntime 1.32 on macOS includes Microsoft telemetry, which saves a device id and logs events.
  code-intel sets `ORT_DISABLE_TELEMETRY=1` before onnxruntime loads, unless you've set that variable yourself, and
  also calls `disable_telemetry_events()`. code-intel itself sends nothing.
