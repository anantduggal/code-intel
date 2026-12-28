# Pull requests

A pull request's diff shows what changed, but not what depends on it. On every pull request code-intel posts **one**
comment with the [`diff-impact`](terminal.md#diff-impact-what-a-diff-can-break) report and edits that same comment on
each push, so the conversation is not buried under a new report per push.

The comment shows:

- the changed symbols (hunk-level, most-called first) and every dependent by tier (will break / may not fit / use it
  directly / likely / may need testing), with the reason why one breaks;
- **callers outside the diff**: code that depends on the change but that the pull request does not touch, with the lines of
  its calls;
- **removed but still referenced**: a deleted definition that code still uses, and, listed apart, uses that another
  definition answers now and uses that the code does not settle;
- dead code the diff adds, and hubs (8+ callers) it touches, with the tests that reach them;
- the tests to run, as commands to copy: `pytest`, `go test`, `cargo test`, or in JavaScript and TypeScript the project's own test script. Tests in
  another language are named as files. Every location links to the head commit.

## What changed since the last push

Because the comment is edited in place, a reviewer coming back sees the new report but not what the push changed.
From the second push on, one line under the comment's title says it:

> **Since the last report** (`3f2a9c1e`): 1 new finding, 2 fixed, 3 still open · 1 more changed symbol (`bulk_price`)
> · 1 no longer changed · dependents 41 → 37

- **Where the last report comes from.** The comment carries it in a hidden line under its marker: the head it was
  built at, short hashes of the changed symbols and of the callers outside the diff, the ids of the findings it shows
  (errors and warnings), and the number of dependents. The next run reads that line from the comment it was about to
  edit anyway. That is no extra API request, no cache and no artifact.
- **Findings are compared only when both runs' graph checks were complete.** If either run's checks failed or cut
  their list, a finding that is missing may not be fixed at all, so the line says "findings not compared" instead.
- **The "no change" wording names only what was compared.** A list longer than 300 entries is not kept, so it is
  never compared.
- The line costs under 1 ms. The hidden state is about 1.6 KB for a 40-symbol pull request, and at most about 8 KB
  at the 300-entry cap.

Locally, `--previous comment.md` compares with an earlier run's `--output` file.

## The GitHub Action

```yaml
# .github/workflows/code-intel-pr.yml
on:
  pull_request:
  push:
    branches: [main]        # each push to main caches a graph that pull requests build on incrementally
permissions:
  contents: read
  pull-requests: write
jobs:
  report:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }          # both commits are needed to diff them
      - uses: anantduggal/code-intel/.github/actions/code-intel-pr@main
        with:
          fail-on: removed-referenced     # optional gate; also will-break-outside, new-dead, untested-hub
```

The action restores the graph cached for the pull request's base commit and builds the head incrementally over it.
With no cache it builds in full. An action that is named by a commit from before the notes on graphs (`.git/code-intel/`) restores none of them, so
each run builds in full with the newest program: name a newer commit, or `@main`. A fork's token cannot comment: the action then prints a warning, writes the report to
the job summary and still passes, so a fork's pull request is never red over a permission it cannot have.

If GitHub cannot list the comments, `pr --post` saves the new report without a comparison and skips posting.
The report stays in the job summary and the file named by `--output`. A connection failure, an unreadable response or
an HTTP rate limit fails the job. If GitHub cannot confirm who wrote an earlier comment, the job warns and leaves
the comment alone. The separate review still posts new findings. After a lost reply to a write, the next push checks the existing comment and review findings
before posting.

`will-break-outside` fails for a caller outside the diff that will break, and for one of which nobody can tell whether its call fits the new
parameters. A changed body fails nothing.

Inputs: `install` (what to `pip install`, default this repository), `python-version`, `build-args`, `fail-on`,
`review`, `review-event`, `docs`, `docs-dir`, `docs-branch`, `github-token` and `graph-dir`.

## The review

Next to the comment, the action posts the report's findings (from the graph checks) as one **GitHub review**, so
each one sits on the line it is about:

- a finding on a line this diff changes is an inline comment: on the new line (`RIGHT`), or on the deleted line
  (`LEFT`) when it is about code the pull request removed. Each comment carries the evidence a reviewer cannot see
  in the diff (call sites in untouched files, marked "not in this pull request"), the fix, and the tests that reach
  it;
- a finding anywhere else (a file the pull request never touched) is listed in the review's body. GitHub rejects a
  whole review when one comment sits on a line its diff does not show, so these are never anchored;
- each finding has a stable id, hidden in its comment. A later push posts only the findings that are not on the pull
  request yet, and a push with nothing new posts no review. The comment above it is still edited on every push.

When a later push fixes a finding, so that the checks no longer report it, its thread gets a reply "Fixed in
`<sha>`" and is resolved. The open threads are then the problems that are still there. If the finding comes back,
the thread is reopened. Two rules keep this from closing anything it should not:
- it acts only when the findings are complete: the checks ran, none failed, and none were cut. Otherwise a missing
  finding means unknown, not fixed;
- a thread a person resolved, or reopened after the "fixed" reply, belongs to them and is left alone.

`resolve-fixed: "false"` (locally `--keep-fixed`) leaves threads as they are. Why it works this way:
[decision 0027](decisions/0027-fixed-findings-resolve-their-threads.md).

`review: "false"` turns it off. `review-event: request-changes` blocks the merge while a new finding is an error;
the default is a plain comment. Locally, `code-intel pr --base main --head HEAD --review` prints where each finding
would go, without posting.

## Committed docs (opt-in)

A repository that keeps its code docs in its own tree, rather than building a site from the code on every push, can
let the same action keep them current. With `docs: commit-pr`, each push to the default branch:

1. builds the graph (the same step the comment uses, so the docs cost no second build);
2. runs `code-intel docs --check`: when no page would change, it stops there and commits nothing;
3. otherwise regenerates the pages into `docs-dir` (default `docs/code-intel`) and commits only that folder to
   `docs-branch` (default `code-intel/docs`), rebuilt from the new commit and force-pushed;
4. opens a pull request from that branch, or leaves the open one, which now shows the new pages.

```yaml
on:
  pull_request:
  push:
    branches: [main]
permissions:
  contents: write           # to push the docs branch
  pull-requests: write
jobs:
  report:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with: { fetch-depth: 0 }
      - uses: anantduggal/code-intel/.github/actions/code-intel-pr@main
        with:
          docs: commit-pr
```

For the action's token to open that pull request, the repository must allow it: Settings → Actions → General →
"Allow GitHub Actions to create and approve pull requests". Without it the branch is still pushed and the step fails
on the pull request. The docs branch belongs to the action: an edit pushed to it by hand is replaced on the next run.

It never pushes to the default branch: a person merges the docs pull request. That merge changes no page, so the
push it makes stops at the check, and docs never open a pull request about themselves. The pages are the ones
`code-intel docs` writes: every line is copied from the code or computed from the graph. Off by default; this
repository does not use it, because its site is built from the code on every push to `main`. Why it is built this
way: [decision 0026](decisions/0026-committed-docs-pull-request.md).

## Locally

Nothing is posted without `--post`; without it, `code-intel pr` prints the comment it would post.

| Command | Prints |
|---|---|
| `code-intel pr --base main --head HEAD` | the comment for your branch, as markdown |
| `code-intel pr --base main --head HEAD --previous last.md` | the same, plus what changed since an earlier run's `--output` |
| `code-intel prepush` | the same report as tables, working tree included |
| `code-intel prepush --markdown` | exactly what the comment will say |
| `code-intel prepush --fail-on removed-referenced` | the report, and exits with 1 when a deleted name is still used: for a pre-push hook |

As a git hook (`.git/hooks/pre-push`, executable):

```bash
code-intel prepush --fail-on removed-referenced
```

`bash examples/pr-report-demo.sh` runs the whole flow without GitHub. It creates a throwaway two-commit repository,
writes a fake `pull_request` event, and prints the comment the action would post and the `prepush` tables.

Why it works this way (one edited comment, a review per push for new findings only, anchors only on changed lines):
[decision 0025](decisions/0025-pull-request-feedback.md).
Why the comment carries its own state: [decision 0028](decisions/0028-the-comment-carries-its-own-state.md).

## How the tests are chosen

The tests come from the same selection as [`code-intel tests-for`](tests-for.md). The command lists the tests with a
direct path to the change (calls, fixtures, a method called on an object a fixture builds), closest first, then the
test files the diff edits. A hub counts as tested when any signal reaches it, including a test that only holds an
object of its class, or a test named after it. On click 8.3.2 → 8.3.3 the command lists all 17 test files that run
the changed code (per-test coverage), plus 3 that do not. The 3-hop search it replaced listed 7 of the 17.

## How "removed but still referenced" works

The head commit's graph has no node for a deleted function, so its callers cannot be followed. The report parses the
changed files as they were to know what is gone, and reads each file that still has the name. In Python the scopes, the
imports and the class of the object say whether the name means the deleted definition; in TypeScript and JavaScript the
imports do. The answer is one of three: it breaks, another definition answers now, or the code does not settle it (an
object of unknown class, a guarded import, a string, `getattr` with the name). In Go a function, a type, a constant or a variable of a package is
settled by the package, its builds and the scopes: with `Limit` renamed in `money/money.go`, `money.Limit` breaks, and a `Limit` of the function's own
does not. In other languages, and for a method of Go, a use is found by name alone and is always the third. A name put together at run time is not
found.

In Python a constant or a variable goes the same way: with `LIMIT = 30` renamed in `shop/rates.py`, `from shop.rates import LIMIT` in another file fails
when it is loaded. Only a file that can take the name from there is read, so an ordinary word like `now` or `log` is no use of it.

A name that a file had only by an import goes the same way, too. With `from shop.tax import rate` taken out of `shop/api.py`, or moved into a function, `rate` is
still defined, and `api.rate()` in another file fails. So the names that a changed Python, TypeScript or JavaScript file passed on are compared, too, and those that
nobody can take from there any more are listed with who still does.
