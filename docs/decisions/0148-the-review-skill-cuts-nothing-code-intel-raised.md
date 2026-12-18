# 0148. The review skill cuts nothing code-intel raised

**Status:** Proposed (`integrations/claude-code/skills/review-with-code-intel/SKILL.md`,
`code_intel/review/stored_findings.py`, the markdown heading in `code_intel/review/review_context.py`). Amends 0145 and
0146.

## Context

A model can only check what it is shown. The review skill loaded code-intel's review context within its default token
budget, so flags past the budget were named only in a count. Its list of code-intel's own findings showed at most 3
evidence rows per finding. On a development set, code-intel often had a fact at the bug that the model was never
shown, because it fell past a cap.

## Decision

- The skill loads `code-intel review-context --all --format markdown`: every flag, each with all its context, with no
  budget.
- `code-intel review-findings` lists every finding with every evidence row, and its heading reads `N of N raised`.
- The review context's markdown heading reads `N of M raised about this change` (shown of all raised), before the
  count of those that did not fit. With `--all` it reads `N of N`, and a reader can see that nothing was cut. Every
  reader of the heading checks only its `## CODE-INTEL FLAGS: ` prefix, which is unchanged.

## Alternatives

- **Raise the budget.** Any budget cuts something on a large change, and the cut falls where the model can't see it.
- **Rank better and keep the cap.** Ranking decides what comes first; it does not put the rest in front of the model.

## Evidence

- `test_review_pack.py`: the skill's command takes `--all`, and run on a planted change its heading reads `N of N`
  with 0 that did not fit. A finding with 7 evidence rows shows all 7, and the list's heading reads `2 of 2`.
- Related specs of the review context, the issues, the peers block and the places count all pass.

## Consequences

- The skill's context grows with the change: a large change loads a long context. Claude Code's 2-minute limit on a
  skill's command bounds the time to build it, not its length.
- A harness can check from the headings alone that nothing was cut: `N of N` in both.
