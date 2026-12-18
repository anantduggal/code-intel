# 0146. The review skill asks the model to answer each of code-intel's own findings

**Status:** Proposed (`integrations/claude-code/skills/review-with-code-intel/SKILL.md`, the `review-findings`
command in `code_intel/review/cli.py`, `code_intel/review/stored_findings.py`). Builds on 0145.

## Context

Since 0145, the review skill puts code-intel's review context in front of the model when it loads: the flags, with
their proof and code. code-intel's review also reaches conclusions of its own: the issues `code-intel review` reports
for the change. A model that reads the flags can still pass over those issues, and a review that is meant to test
code-intel against the model should show it what code-intel raised and require an answer to each.

## Decision

- A new command, `code-intel review-findings`, reads a stored review output (`code-intel review --format json`, or a
  list of its issues) from `--findings FILE` or `CODE_INTEL_REVIEW_FINDINGS`. It prints the change's issues numbered
  F1, F2, ... in the review's order. Each line gives the severity, the site as `(path:line)` (`, base` for a deleted
  line), the symbol or "from code-intel's checks", what goes wrong and the fix, then up to 3 evidence rows. The bugs
  already there and the design notes are not listed.
- With no file it prints `## CODE-INTEL FINDINGS: none given` and exits 0, so the skill still loads for a user who has
  no stored review. A file that is missing, is not JSON, or holds no list of issues exits 2. That aborts the skill, so
  a run meant to have findings never goes on without them.
- `--format json` (schema `code-intel.review-findings/1`) gives the same rows with their ids, and `given`, for a
  harness.
- The skill runs the command when it loads, as a second `` !`command` `` line after the review context, and
  pre-approves it. The frontmatter's patterns are space-separated, as in the skills documentation's own example. The
  two commands don't depend on each other, so their order doesn't matter.
- The model's answer adds a second log line, `code-intel findings: ` followed by the list's first line (or `MISSING`).
  Its section `## code-intel findings` gives one line per number: `F<n>: CONFIRMED (path:line) ...` with what breaks,
  or `F<n>: REFUTED (path:line) ...` with the code that shows it cannot happen. A harness counts the numbers with no
  line as not answered.
- CONFIRMED findings go into the final report beside the model's own. Each section is ranked by true risk: what
  breaks, how likely, and how wide (`impact`), not by who found it or how sure the first reader was. The skill also
  says to ask code-intel every code question, from the first step to the last.

## Alternatives

- **Run `code-intel review` when the skill loads.** It calls a model and takes minutes; Claude Code stops a skill's
  command at 2 minutes, and a user's session may have no model backend for it. A stored output is the review the user
  or the harness already ran.
- **Add the findings to `review-context`.** That answer is model-free and built from the graph alone; mixing a
  model's conclusions into it would blur what code-intel proves with what a model claimed. A separate command keeps
  both answers as they are.
- **Ask the model to "consider" code-intel's findings.** Nothing could count whether it did. A numbered list with one
  required line per number can be counted without a model.

## Evidence

- `test_review_pack.py::test_the_review_skill_puts_code_intels_own_findings_in_front_of_the_model_and_asks_for_an_answer_to_each`:
  - the installed skill has both commands before step 1 and pre-approves both;
  - run through the real CLI with a stored output in the environment, the list opens with
    `## CODE-INTEL FINDINGS: 2`, numbers the change's two issues in order with their sites, and leaves out the bug
    already there;
  - the skill names the log line and both answer forms.
- `test_review_pack.py::test_review_findings_says_when_none_were_given_and_stops_on_a_file_it_cannot_read`: no file
  gives "none given" with exit 0; an empty review gives 0; a bad or missing file exits 2; a bare list of issues works;
  the JSON carries ids and `given`.

## Consequences

- A harness that tests code-intel against a model sets `CODE_INTEL_REVIEW_FINDINGS` to the stored review of the same
  change and the same code, and checks for the second log line and one `F<n>:` line per number.
- The model's answer is longer by one line per code-intel finding.
