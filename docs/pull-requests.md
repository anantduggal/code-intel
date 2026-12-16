# Pull requests

A pull request's diff shows what changed, but not what depends on it. On every pull request code-intel posts **one**
comment with the [`diff-impact`](terminal.md#diff-impact-what-a-diff-can-break) report and edits that same comment on
each push, so the conversation is not buried under a new report per push.

The comment shows:

- the changed symbols (hunk-level, most-called first) and every dependent by tier (will break / likely / may need
  testing);
- **callers outside the diff**: code that depends on the change but that the pull request does not touch;
- **removed but still referenced**: a deleted definition whose name another file still reads;
- dead code the diff adds, and hubs (8+ callers) it touches, with whether any test reaches them;
- the tests to run, as a `pytest` command. Every location links to the head commit.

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
With no cache it builds in full. A fork's token cannot comment: the action then prints a warning, writes the report to
the job summary and still passes, so a fork's pull request is never red over a permission it cannot have.

Inputs: `install` (what to `pip install`, default this repository), `python-version`, `build-args`, `fail-on`,
`github-token` and `graph-dir`.

## Locally

Nothing is posted without `--post`; without it, `code-intel pr` prints the comment it would post.

```bash
code-intel pr --base main --head HEAD             # the comment for your branch, as markdown
code-intel prepush                                # the same report as tables, working tree included
code-intel prepush --markdown                     # exactly what the comment will say
code-intel prepush --fail-on removed-referenced   # exit 1 when a deleted name is still used: a pre-push hook
```

As a git hook (`.git/hooks/pre-push`, executable):

```bash
code-intel build --incremental --repo . >/dev/null && code-intel prepush --fail-on removed-referenced
```

`bash examples/pr-report-demo.sh` runs the whole flow without GitHub. It creates a throwaway two-commit repository,
writes a fake `pull_request` event, and prints the comment the action would post and the `prepush` tables.

## How "removed but still referenced" works

The head commit's graph has no node for a deleted function, so its callers cannot be followed. The report matches the
diff's removed `def` and `class` lines against the names each file reads in the head graph; a name still read
somewhere is still referenced. This is approximate: a different definition with the same name can hide a hit, and
dynamic use (`getattr`, registries, configuration) is invisible.
