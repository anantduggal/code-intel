# 0032. A model's review finding is kept only where the graph can place it

**Status:** In progress (`code-intel review --llm`; the measurement arms in `eval/review/llm_arms.py` have not run
yet). Extends [0030](0030-review-on-two-snapshots.md).

## Context

The graph checks of [0030](0030-review-on-two-snapshots.md) see structure: calls, references, overrides,
conditions. They do not see meaning: a wrong constant, two arguments of the same type swapped, a branch that now
does the wrong thing. A model can see those.

On its own, though, a model reviewing a diff:
- invents findings, often at a plausible `path:line` that does not exist or is unrelated to the change;
- cannot see callers outside the diff, which is where most breakage lands (on click, all 9 broken calls of
  `_split_opt` are in files the diff does not touch).

A reviewer who is shown invented findings learns to skip all of them.

## Decision

- **The model reads the graph's facts.** It gets the diff, the graph findings (as facts not to repeat) and the
  graph context per changed symbol: signature before and after, callers with their lines (marked when outside the
  diff), tests, and the hunk. These are the same facts `code-intel review --context` prints.
- **Its answers are checked against the graph before they are kept.** A model finding must cite a `path:line`
  that exists on the side it names, and the line must be in one of three places:
  - changed code;
  - inside a changed symbol;
  - on a site the graph itself cited (a caller, an importer).

  Anything else is dropped as unplaceable, and the review's notes say how many were dropped.
- **Kept findings rank below firm graph evidence.** They carry rule `llm`, `source: "llm"` and confidence 0.5,
  or 0.6 when the cited line contains the named symbol. Findings rank by severity and then confidence. At the same
  severity, a model finding therefore sits below a graph finding with firm evidence (a broken call is 0.95).
- **Optional, off by default.** `--llm` needs the `synthesis` extra and `ANTHROPIC_API_KEY`. Without them, or on
  any model or network error, the review runs as usual and says why the model pass was skipped.

## Alternatives

- **Keep every model finding, labelled as unverified.** It costs nothing, but invented findings at confident
  locations train reviewers to ignore the whole section.
- **Ask the model to verify itself** (a second "are you sure?" pass). That makes the model more consistent, not
  more grounded: it can confirm a line it never read.
- **No model at all.** Then semantic mistakes inside a changed function are never reported. The seeded benchmark
  covers only structural breakage, so it cannot show this gap; `llm_arms.py` exists to measure it.

## Evidence

- `code_intel/tests/test_review_pack.py::test_llm_pass_keeps_only_findings_the_graph_can_place`: a fake model
  returns three findings on a shop repository:
  - one on the changed line, which is kept;
  - one on an unrelated, unchanged line, which is dropped;
  - one on a file that does not exist, which is dropped.

  The prompt contains the graph section. No network is used.
- Still to run (needs a model key):
  `python -m eval.review.llm_arms --cases <seeded results> --arms plain,graph+llm` on the same seeded cases as
  [0030](0030-review-on-two-snapshots.md). It compares a model given only the diff with one given the diff plus
  the graph context, scored with the same matcher. The record moves to Accepted when that run's numbers are in.

## Consequences

- A real problem that the model places on an unchanged line the graph did not cite is dropped. That is the price
  of keeping the section trustworthy.
- The prompt grows with the graph context. It is bounded: the diff is cut at 60,000 characters and the graph
  context at 24,000 characters (8 callers per symbol).
- The model is a vendor dependency only behind an optional extra. CI without a key runs the deterministic review
  alone.
