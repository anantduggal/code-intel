# 0013. Generated docs regenerate fully; only pages that differ are written

**Status:** Accepted (`code-intel docs --dry-run / --check`, `9294691`).

## Context

`code-intel docs` runs in CI after every merge, and the job commits the pages when they differ. It needs two things:
- an unchanged repo must produce no diff at all, or the job commits on every merge;
- a changed repo must update *every* page the change affects, or the committed docs drift from the code.

The natural speed-up is to scope the run by the diff, `--since REF`: regenerate the modules the diff touched,
plus their call neighbours. That was proposed for the CI job, and it fails the second requirement.

## Decision

- Every run regenerates every page in memory, compares each one with the file on disk, and writes only the pages
  whose bytes differ. Pages that the previous `docs.json` listed and this run no longer produces are removed.
- `docs.json` is rewritten only when a page or one of its facts changed. Its `commit` means "pages last
  regenerated at", so a merge that touches no documented fact leaves the whole folder byte-identical.
- `--dry-run` reports added / changed / removed / unchanged and writes nothing. `--check` exits 1 when anything
  would change.
- No `--since`.

## Alternatives

- **Diff-scoped regeneration (`--since REF`).** A page cites its module's callers and callees, so a change in one
  module can make a page elsewhere wrong. Remove a call from module A into module B: B's page still lists A as a
  caller, yet after the change A is no longer B's call neighbour, so a scope computed from the new graph misses B.
  Patching that (neighbours from the old pages' links, from IMPORTS as well as CALLS, renamed paths from
  `git diff -M`, a fallback when the recorded commit is not an ancestor) adds rules whose only purpose is to
  approximate the full run. The approximation would need its own differential test, "scoped == full on a real
  history", to be trusted.
- **Write every page on every run.** Simple, but every merge becomes a docs commit, and mtimes churn for tools that
  watch the folder.
- **Record HEAD in `docs.json` on every run** (the first version). It made every merge a one-line docs diff.

## Evidence

- code-intel itself, at the merge of this decision: `code-intel docs` wrote 18 pages in 1.8 s from the graph the
  build had saved (nothing re-parsed). A second run wrote 0 files, and `--check` exited 0.
- Facts on those pages, graded by `python eval/docs_facts.py --docs OUT --src . --db DB --json`: sym 469/469,
  edge 143/143, doc 17/17, count 17/17.
- `code_intel/tests/test_module_docs.py`:
  - `test_manifest_keeps_its_commit_while_no_page_changes`: an unchanged regeneration leaves `docs.json`
    byte-identical, and a changed page moves its commit;
  - `test_dry_run_writes_nothing_and_reports_each_change`: the classification is exact;
  - `test_cli_check_exits_1_only_when_stale`.

## Consequences

- Run time grows with the repo, not with the diff. That is acceptable while a full run stays in seconds. If a
  measured repo makes it too slow, `--since` can return as a speed option, but only behind the "scoped == full"
  differential test.
- An optional LLM summary must not break the no-diff rule. It is cached per page by its facts: it is regenerated
  only when they change, and kept, marked stale, by runs without a key. See
  [0008](0008-deterministic-outputs.md).
