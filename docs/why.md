# Why the code is the way it is: `why`

`code-intel why SYMBOL` answers "why is this like this?" with a short timeline built from the repository's own
history. Every line cites a commit, a PR or issue number, or a `file:line`:

- the commit that introduced the symbol's current lines;
- the commits that changed them, with their PR and issue numbers and the reasons their messages state;
- the comments in the code that say why (`NOTE`, `HACK`, `TODO`, "because ...");
- the docs that mention the symbol.

With pallets/click cloned into `click`, typed in the folder that holds `click`:

```console
$ code-intel why Context.invoke --db click/.code-intel/graph.db
# why: Context.invoke [Method] src/click/core.py:732-783
Introduced 2014-04-24 in 23d3f68126 "Added docs for building complex click applications" (Armin Ronacher).
14 commits changed these lines (git log -L; 0.5 s); today's lines come from 10 of them.

Changes, newest first:
- 2021-10-10 662a30e4ee invoke type casts default values  (3 lines today)
- 2021-04-09 043511294a Fixed inconsistency in forwarding params  (PR #1840; 8 lines today)
- 2020-08-16 4f3844656a implement Context.to_info_dict  (PR #1623)
- 2020-08-09 ca4e4d96e5 add Command.context_class  (2 lines today)
- 2015-03-31 0d9731e97c Removed deprecated functionality.  (1 line today)
- 2014-08-14 bb42d2eda4 Handle defaults for context invoke.  This fixes #201  (refs #201; 17 lines today)
- 2014-04-30 506e4e7f4e Added support for command forwarding.  (1 line today)
- 2014-04-24 23d3f68126 Added docs for building complex click applications  (introduced; 1 line today)
- 3 mechanical: a63679e77f Type hinting: improve decorator annotati (2022-11-09), 0103c95706 add typing annotations (2021-04-23), 93ba3ba112 apply black (2020-03-06)
+ 3 more: git log -L 732,783:src/click/core.py

In the code:
- src/click/core.py:775 why: Track all kwargs as params, so that forward() will pass them on in subsequent calls.

Docs that mention it:
- CHANGES.rst:303 - ``Context.invoke`` creates new contexts of the same type, so a
- CHANGES.rst:454 - Add all kwargs passed to ``Context.invoke()`` to ``ctx.params``.
- docs/advanced.rst:160 possible nonetheless. For this, you can use the :func:`Context.invoke`
```

## Where the answer comes from

History is read when you ask, so the answer includes the latest commit without an extra build step.
If your clone has the commits but lacks old file contents (for example, `git clone --filter=blob:none`),
`why` and `changes SYMBOL` can fetch the missing versions from the remote using your Git connection settings.
Once those versions are present, the same question needs no further download.

| Source | What it gives |
|--------|---------------|
| `git log -L <start>,<end>:<path>` | Every commit that changed the symbol's current lines. The oldest one introduced them. |
| `git blame` of the same lines | How many of today's lines each commit still owns, which ranks the commits. |
| Commit messages | PR numbers (squash subjects `... (#123)`, or the `Merge pull request #123` commit that brought the change in), issue and ticket references (`Fixed #12345 --`, `fixes #201`, `gh-123`, issue URLs), and the sentences that state a reason or a constraint |
| Comments in and just above the symbol | `NOTE`, `HACK`, `WORKAROUND`, `XXX`, `TODO`, `FIXME`, and prose such as "because", "so that", "must", "never" |
| Docs (`*.md`, `*.rst`, `*.txt`, `*.adoc`) | Lines that name the symbol: ADRs and design docs first, then changelogs, then guides |

- **Mechanical commits are folded into one line.** These are formatters, typing passes, typo fixes, and the shas
  listed in `.git-blame-ignore-revs`. They change lines without saying why. Blame also skips the listed shas, so
  "today's lines" names the commit that last changed what a line means.
- **The history walk has a timeout.** `git log -L` is exact, but its cost grows with the file's history. After
  `--timeout` seconds (default 5) the answer comes from blame alone and says so. `--blame-only` skips the walk.
  Blame runs in parallel with the walk, so the answer waits for the slower of the two, not their sum.

```console
$ code-intel why shop/cart.py --db .code-intel/graph.db
$ code-intel why Cart.total --commits 12 --db .code-intel/graph.db
$ code-intel why QuerySet.filter --timeout 2 --db .code-intel/graph.db
$ code-intel why Cart.total --blame-only --json --db .code-intel/graph.db
```

- A file gives its own history (`git log --follow`).
- The answer is capped at 1,500 tokens by default (`--budget`). It drops whole entries, never half of one.
- `--json` returns the same data, including every commit, for scripts and other tools.

## Measured

The test: on pallets/click and Textualize/rich, 100 functions, methods and classes per repo, drawn at random
(seed 11). The oracle is `git log -L` over each symbol's lines, run with no timeout: the exact commits that changed
them. The bars were fixed before measuring.

| | click | rich |
|---|---|---|
| Answers from the full history (no timeout fallback) | 100% | 100% |
| Cited commits that are in the oracle | 99.8% | 99.5% |
| "Introduced by" equals the oracle's oldest commit | 100% | 100% |
| Substantive oracle commits listed (recall@8) | 100% | 100% |
| Blame alone: oracle commits it finds / right introducing commit | 75% / 72% | 82% / 79% |
| Latency per call, p50 / p95 (normal priority, busy machine) | 174 / 339 ms | 148 / 244 ms |
| Answer size, median / max | 183 / 709 tokens | 141 / 405 tokens |

- **The few cited commits not in the oracle** come from `git blame`. Blame and `git log -L` track lines with
  different algorithms, so they occasionally disagree on which commit last touched a line.
- **PR numbers**, checked against GitHub's commit → pull request API on 50 sampled commits:
  - every PR `why` attached was the right one (30/30);
  - it found a PR for 30 of the 31 commits that GitHub links to one. The miss was merged without a merge commit or
    a `(#N)` subject, so git has no trace of the PR.
- **Issue and ticket references:** 36 of 36 parsed references, hand-checked, are real references in the message.
- **Mechanical commits** (formatters and typing passes) are 23% of the commits that touched click's sampled
  symbols, and 4% on rich. They are folded into one line.

## Turn it on in the MCP server

`why` is an opt-in tool, like [`trace`](trace.md) and [`span`](span.md). You can turn it on by name, with the group
`advanced`, or with `all`:

```console
$ CODE_INTEL_TOOLS=core,why code-intel serve --db .code-intel/graph.db
```

Or set it in `.code-intel.toml` at the repository root:

```toml
[mcp]
tools = ["why"]          # or ["advanced"]
```

The MCP tool takes `symbol`, `max_commits`, `history` and `token_budget`.

## Not covered yet

- PR descriptions and review threads from GitHub. The PR number is shown, so the link is one step away. Fetching
  their text needs the network, so it will be an opt-in, cached step.
- Reasons stated only in a PR description or a ticket, and not in the commit message.

The design, and the alternatives it beat: [decision 0035](decisions/0035-why-reads-local-git-at-query-time.md).
The benchmark's commands: `eval/why/README.md`.
