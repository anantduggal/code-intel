# Design decisions

One short record per design decision that shapes code-intel: the problem, what was chosen, what lost and why, and
the measurement behind it.

## Adding a record

A change that makes a design decision adds one file, `docs/decisions/NNNN-slug.md`, and nothing else. The table
below and the site's navigation are built from the records when the site is built (`tools/docs_hooks.py`), so no
other file lists them.
- **Title**: the first line is `# NNNN. Title`, with the next number in your block (see [Numbering](#numbering)).
  Front matter above it is allowed but not read: the table comes from the title line and the Status line.
- **Status**: a `**Status:**` line saying Accepted, Proposed or In progress. The site reads the commit an Accepted
  record arrived in from git, and shows it in the table and on the record's page. Name commits on the line only
  when the decision spans several, for example "Accepted (`0f78b5e` to `50910d6`)". If the record
  extends, refines or supersedes an older one, it says so there with a link, for example "Refines
  [0006](0006-calls-traced-below-l3.md)." For several, list them after the verb: "Refines
  [0055](0055-precise-mode-scip-overlay.md) and [0056](0056-precise-mode-jvm-rules.md)." Each older record's page then
  names the newer one. The older file is not edited, so the reasoning at the time stays readable.
- **Five sections**, which `code_intel/tests/test_docs_site.py` checks:
  - **Context**: the problem and the evidence that it mattered.
  - **Decision**.
  - **Alternatives**, and why they lost.
  - **Evidence**: the numbers, with the commit and the command that produced them.
  - **Consequences**: what follows, including the costs.

Numbers quoted from a commit were measured when that commit landed. [Benchmarks](../benchmarks.md) has the current
ones.

## Records

<!-- decision-records -->
The table of records is built with the site. In the repository, the records are the numbered files in this folder.
<!-- /decision-records -->

## Numbering

Work that runs in parallel takes record numbers from its own block, so two changes written at the same
time never pick the same number. Records are listed in number order. Gaps are numbers not used yet, and a number
says nothing about when its decision was made.
