# 0008. One input, one output: deterministic tool answers and generated docs

**Status:** Accepted (`81a8c9a` for the MCP tools; `code-intel docs` from its first version).

## Context

Two builds with identical stored rows answered `impact(Console)` on rich with different "tests that reach it"
files. Query results come back in storage order, and several lists were only partly sorted:
- BFS insertion order;
- sorts on (depth, confidence) only;
- `ORDER BY confidence DESC LIMIT n`, where which tied rows survived the cut depended on storage.

Nondeterminism like this is a cost everywhere answers are compared:
- an agent A/B run cannot tell a change from noise;
- a cache keyed by graph revision returns answers that differ from a fresh query;
- generated docs committed by CI produce a diff on every run.

## Decision

- **Tools:** one key, `formatting.stable_key`, orders every symbol list: hop distance, then confidence (high first),
  then path:line, then id. Cypher queries order on the same fields *before* their `LIMIT`.
- **Generated docs (`code-intel docs`):**
  - no timestamps;
  - "recent" is measured from the HEAD commit's date, not the wall clock;
  - every list has a total order;
  - writes are atomic;
  - pages of modules that disappeared are removed using the previous manifest.

  A rerun on an unchanged repo changes no byte.
- **Docs CI:** commit only when the output changed. That is safe only because of the rule above.

## Alternatives

- **Sort at display time only:** misses the ties a `LIMIT` already cut in the database.
- **Tolerate small differences in tests:** hides real regressions behind the noise band.
- **Snapshot the answers:** freezes today's order, but explains nothing and breaks on every intended change.

## Evidence

- `code_intel/tests/test_deterministic_outputs.py` builds the same graph in four storage orders and requires
  byte-identical `impact` (both formats), `context` and `callers`. Against the old code, `impact` differed for every
  seed (`81a8c9a`).
- `code_intel/tests/test_module_docs.py` regenerates the docs and requires identical bytes, and requires removed
  modules' pages to be deleted.

## Consequences

- Every new list in a tool answer or a generated page needs a total order with a final unique key (the id or the
  path).
- Speed work that changes storage order (bulk loads, parallel parsing) must leave answers byte-identical. That is
  checkable, so it is checked.
