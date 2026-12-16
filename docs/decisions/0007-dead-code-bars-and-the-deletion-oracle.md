# 0007. Dead code graded by a deletion oracle against pre-registered bars

**Status:** Accepted. The oracles are in `eval/dead/`; how they decide a verdict is
[0070](0070-dead-code-oracle-design.md).

## Context

Dead-code reports went through two failure modes:
- **Flag too much.** At the base, the analysis flagged 409 symbols on click, 663 on rich and 237 on code-intel. On a
  hand-labelled sample of 40 rows per repo, precision was 0.025, 0.00 and 0.025.
- **Flag nothing.** Liveness rules cut the flags to 3 / 3 / 14, and labelled precision became 1.00. But click then
  had 0 confirmed-dead symbols, recall had never been measured, and the default output named no symbols at all.
  Precision bought by flagging nothing is not a dead-code finder.

A hand-labelled sample cannot settle this. It only grades what was flagged, so it says nothing about what was missed,
and it is small.

## Decision

Grade dead code with oracles that do not come from the graph, against bars fixed before any data is seen:
- **Deletion oracle (precision):** in a temp copy:
  1. delete the symbol;
  2. byte-compile;
  3. import every module;
  4. run the tests;
  5. search for the name as a string.

  Verdicts: dead, alive or unsure.
- **Planted dead code (recall):** at least 50 plants per repo.
- **Git-history dead code (recall):** real deletions that maintainers made, confirmed at the parent commit.
- **Bars:**
  - confirmed tier precision ≥ 0.95;
  - planted recall ≥ 0.90;
  - history recall ≥ 0.80;
  - beat vulture on F1 over the same sets;
  - a "possibly dead" tier only if its precision is ≥ 0.60, otherwise hidden by default.

  The bars change only by a dated amendment, never after seeing results.
- **Output:** the default lists the symbols with path:line, the reason and the evidence.

## Alternatives

- **Hand labels only:** what produced the hollow 1.00. They cannot measure recall.
- **Agreement with vulture:** vulture is a competitor, not a ground truth. Agreeing with it measures similarity.
- **Choosing the bars after the first run:** invites moving them to wherever the result lands.

## Evidence

- Flags and labelled precision at the base and after the liveness rules: `python eval/score_labels.py` (see
  [Benchmarks](../benchmarks.md) for today's sample).
- Dogfooding on code-intel found false positives the sample missed: registry-decorated checks, and a constant
  read only inside a module-level f-string.

## Consequences

- A dead-code change lands with deletion-oracle precision and planted and history recall. A labelled-sample number
  alone is not enough.
- An unresolved name read is a call-graph gap. It keeps the symbol alive and is reported to the resolver work (see
  [0003](0003-resolution-tiers-and-confidence.md)); it is never a reason to call the symbol "possibly dead".
