# Retrieval eval

This measures what the `query` tool returns on real public repos, with query sets generated from the index itself.
No labelling is needed, except for the optional concept set.

```bash
# 1. fetch and index the pinned public repos (click 8.1.7, rich v13.9.4, django 5.1.4)
uv run --python 3.12 bash eval/retrieval/fetch_repos.sh ~/.cache/code-intel-eval
# 2. index code-intel itself
uv run --python 3.12 code-intel build --repo . --db .code-intel/graph.db
# 3. run (legacy = today's BM25-only path; engine = the fused search engine)
uv run --python 3.12 python eval/retrieval/run.py --repo . --concept eval/retrieval/concept_self.json --out before.json
uv run --python 3.12 python eval/retrieval/run.py --repo ~/.cache/code-intel-eval/django --retriever engine \
    --baseline before-django.json
# 4. replay PreToolUse events through the augmentation hook
uv run --python 3.12 python eval/retrieval/hook_replay.py --repo ~/.cache/code-intel-eval/rich
```

| Set | How it is built | What it checks |
|---|---|---|
| exact | 100 random non-test symbol names (seed 0); gold is every symbol with that name | an exact identifier ranks its definition first |
| literal | 80 single-line string constants, unique in the repo; gold is the innermost enclosing symbol | a pasted error message or log line finds its source |
| concept | `concept_self.json`: 30 hand-written paraphrases on code-intel itself | natural-language queries; gold ids that drift are reported, not scored |
| scoped | the first 30 exact queries with tests excluded | a filter must not cut the result list short |
| nonsense | 20 fixed identifiers that occur nowhere | the honest answer is no results |

Metrics: hit@1, recall@10 (any gold in the top 10), MRR@10, short lists, zero-result count, and p50/p95 latency. Pass
`--baseline` with an earlier `--out` file to print before → after.
