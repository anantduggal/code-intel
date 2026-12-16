# 0004. Layer 1 (per-file facts) and Layer 2 (whole-graph analysis)

**Status:** Accepted for Layer 1. In progress: marking Layer 2 as pending after an incremental build.

## Context

An incremental build re-parses only the files a change touched. That is sound for facts that depend on one file and
what it imports. It is not sound for analyses that read the whole graph: one new call can merge two communities,
change a process, or make a symbol alive. Patching those in place made incremental builds drift from full builds
in ways that were hard to see.

## Decision

Split the graph into two layers with different update rules:
- **Layer 1, per-file facts:** files, symbols, imports, calls, heritage and type use. An incremental build updates
  them exactly; the target is byte-identical to a full build.
- **Layer 2, whole-graph analysis:** communities, processes and coupling (and dead code, which reads every edge). An
  incremental build reruns it when a change is large enough to move it. Otherwise it should be marked pending and
  recomputed off the query path, never silently left stale.

## Alternatives

- **Always rebuild everything:** correct, but a one-file change then costs a full build (tens of seconds on Django).
- **Patch Layer 2 locally:** community detection (Leiden) and processes are global, so a local patch is a guess. The
  differential test caught exactly this drift.
- **One layer with best-effort incremental updates:** no clear contract on what is exact, so nobody can tell
  which answers to trust after an incremental build.

## Evidence

- Incremental == full on click's real history (39 replayed commits): 17/39 steps identical at `ee45d70`, 37/39
  now, and Layer 1 alone 39/39.
- `code_intel/tests/test_incremental_differential.py` builds every commit of a scripted history twice, once
  incrementally and once from scratch. Layer 1 must match exactly, and Layer 2 is checked by invariants. Any drift
  that no known class explains fails the suite. The known Layer 2 gap stays visible:
  `test_layer2_membership_lost` is a strict xfail ("incremental drops MEMBER_OF for changed symbols and skips Layer
  2"). It starts failing, and must be removed, when the pending marker lands.

## Consequences

- Layer 1 answers (`search`, `callers`, `context`, `impact`) are exact right after an incremental build.
- Layer 2 answers (communities, processes, coupling) can lag. The freshness status has to say so, rather than
  serve stale numbers as current.
- A new analysis must declare its layer: per-file and exact, or global and recomputed.
