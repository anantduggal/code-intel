# 0026. Committed docs: an opt-in mode of the pull-request action, one branch and one pull request

**Status:** Proposed (commits "fix(docs): the index keeps the commit the pages last changed at, not HEAD" and
"feat(action): opt-in `docs: commit-pr`, regenerated docs on their own branch and one pull request"). Refines
[0013](0013-generated-docs-regenerate-fully.md): it keeps "unchanged means byte-identical" true when only HEAD moves.

## Context

Some repositories that adopt code-intel want the generated code docs (`code-intel docs`) committed in their own tree,
next to the code, where they are reviewed like any other change. This repository does not: its site is rebuilt from
the code on every push to `main` and deployed, so nothing generated is ever committed.

A job that commits docs has two ways to go wrong:
- it pushes to the default branch, bypassing review and branch protection;
- it opens a pull request on every merge, including the merge of its own docs pull request. Building the
  first version showed that this is what happened: the index page stamped the HEAD commit, so every commit changed
  `index.md`, and `code-intel docs --check` never said "up to date" after a merge. Decisions
  [0008](0008-deterministic-outputs.md) and [0013](0013-generated-docs-regenerate-fully.md) promise that an unchanged
  repository regenerates byte-identical docs. That held only while HEAD stayed the same commit.

## Decision

- Committed docs are an input of the existing pull-request action, `docs: commit-pr`, **off by default**. It reuses
  the graph the action already builds on each push to the default branch, so it costs no second build.
- On a push to the default branch, the step runs `code-intel docs --check` first and stops when no page would
  change. Otherwise it regenerates the pages, commits only `docs-dir` to `docs-branch`, rebuilt from the pushed
  commit and force-pushed, and opens a pull request from it if none is open. It never pushes the default branch.
- The generator's index keeps the commit already in `docs.json` when every page, rendered with that commit, equals
  the page on disk. The stamp moves only when some page, or the set of pages, moves, and the index and `docs.json`
  always name the same commit.
- This repository never turns the mode on (a test reads every workflow).

## Alternatives

- **A separate `code-intel-docs` action.** It would build the graph again (the build is most of the cost) and give
  adopters a second action to configure.
- **Push to the default branch.** No review, and it fails under branch protection, which most adopters have.
- **A new branch and a new pull request per run.** Every merge leaves another stale docs pull request to close. One
  force-pushed branch keeps exactly one, always holding the docs of the latest commit.
- **Ignore the stamp when checking (diff everything except line 3 of the index).** It hides the bug from the check
  but still commits a changed stamp whenever any page changes, and every consumer of `--check` would need the same
  exception. Fixing the stamp keeps "unchanged means byte-identical" true for all of them.
- **Drop the commit from the index.** The stamp tells a reader which code the pages describe. Kept.

## Evidence

- `code_intel/tests/test_docs_commit_pr.py` runs the step's own shell script from `action.yml` against a local bare
  repository and a stub `gh`:
  - the first push commits only `docs/code-intel/` to `code-intel/docs`, one commit on top of `main`, which is left
    untouched, and opens one pull request;
  - after that branch is merged, the next run prints "is up to date" and calls `gh` not at all;
  - a later code change rebuilds the branch on the new `main` and opens no second pull request.

  The no-loop test fails on the generator without the stamp fix ("1 changed": `index.md`) and passes with it.
- `code_intel/tests/test_module_docs.py::test_a_commit_that_changes_no_page_changes_no_file`: a commit of a non-code
  file leaves every file byte-identical; an edited page moves the stamp and `docs.json` to HEAD. It fails without the
  fix.
- Cost of the fix: one more render of the index, 60 ms (median of 5) on this repository's 24 pages next to a 3.3 s
  `code-intel docs` run. It happens only when HEAD moved and every module page is unchanged, which is the run that
  then writes nothing. A run that changes a page pays nothing extra. Measured with `code-intel build` on this
  repository, then timing `_write_index` and `generate_docs(dry_run=True)` five times each.

## Consequences

- An adopter turns the mode on with one input, plus `contents: write` and the repository setting that lets Actions
  open pull requests (documented in `docs/pull-requests.md`).
- A person merges every docs change; the merge's own push stops at `--check`.
- Hand edits pushed to `docs-branch` are replaced on the next run: the branch belongs to the action.
- Anything that makes a page depend on the HEAD commit alone (a date, a commit count) brings the loop back. The
  moving-HEAD test in `test_module_docs.py` guards that.
- Not yet covered: a repository with more than `DocsOptions.max_commits` (5000) non-merge commits. The owners and
  commit counts come from the newest 5000 commits, so once that window is full, any new commit (the merged docs
  commit included) pushes the oldest one out and changes the pages of the modules it touched. Each merged docs pull
  request then opens the next one. Reproduced with `max_commits=1`: a commit of a non-code file changes `index.md`
  and every module page. The fix belongs to the commit reader (`read_git_history`): keep the docs folder's commits
  out of the window. It is planned as a follow-up on the generated-docs side.
