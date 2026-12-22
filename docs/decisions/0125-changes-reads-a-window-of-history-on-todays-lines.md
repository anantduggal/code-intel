# 0125. changes reads a window of history, counted on today's lines

**Status:** Proposed (`code-intel changes`, `code_intel/advanced/changes.py`).

## Context

Two questions keep coming up when something breaks, or before a release:
- "What moved in this area since the last release?"
- "Did something next to this function change last week?"

They are about a window of history. The graph holds no time. `why` answers for all of history, one symbol at a
time. `detect_changes` maps a diff to whole files, and `tests_for --diff` maps one to symbols, but neither says
which commits did it or what changed next to a symbol.

## Decision

- **A window from a point to HEAD.** `since` is a ref or a date; a date means the last commit before it. The
  answer always shows the commit and date the window starts from.
- **Refs first; a date only when it reads like one.** That is a space, an ISO date, or "yesterday", and it must
  be in the past. Measured: `git rev-parse --since=` reads "garbage words" as now, "v8" as eight days ago, and
  "8.1.6" as a day in 2006. Without this rule, a mistyped tag silently opens a window nobody asked for.
- **Symbols changed: the net diff from the window's start to HEAD, mapped onto today's lines.**
  - These are the line numbers the graph has, so the mapping is exact. It uses review's diff reader
    (`parse_unified`, `LineIndex`).
  - The alternative, mapping each commit's hunks, needs every later commit's line shifts. Without them its line
    numbers drift.
  - A change counts in the innermost symbol around it, as `tests_for --diff` reads a diff.
  - A moved file counts only its edits, on both sides of the move. git pairs a rename only when both of its paths
    are in the diff's pathspec. So under `core/` alone, a file moved in from `shop/` reads as added, with every
    symbol in it "new"; under `shop/` alone, it reads as deleted. When the narrowed diff shows an added or a deleted
    file, the other side of each such move (from a names-only diff of the whole tree) joins the pathspec. The extra
    call happens only then. The commit list uses the old paths of the files moved in: the edits made before the
    move count among the symbols changed, so the commits that made them are listed too.
- **Commits for a symbol: the ones that changed its current lines.** This uses `git log -L` over the window (as
  `why` does over all history), not the file's commits.
  - Commits are read by `why`'s rules: PR and issue numbers, stated reasons, mechanical ones folded.
  - So `why`'s parser and format become public (`parse_log`, `LOG_FORMAT`). One reading of a commit, not a
    second one.
- **Around a symbol: its direct callers and callees that changed.** Tests among them are counted in one line, not
  listed. On click, every one of the 21 changed callers of `Command` since 8.0.0 is a test, which would bury the
  code callers.
- **Opt-in** on the MCP server, like the other advanced tools.

## Alternatives

- **Extend `why` with a `since`.** `why` is the whole story of one symbol's lines. The window question also covers
  files and folders, and what changed next to a symbol, which `why` does not read.
- **Every commit to the symbol's file.** This is cheaper, but noisy. Since 8.0.0, 62 commits touched click's
  `core.py` (3,042 lines), and 2 of them touched `Context.invoke`'s lines. `-L` over the window is bounded by the
  window: 0.37 s for that example.
- **Accept any date git reads.** This is simple, but as measured above, typos become arbitrary windows.

## Evidence

On click 8.1.7:
- `changes Context.invoke --since 8.0.0`:
  - 2 commits changed its current lines, one of them mechanical (folded);
  - it gained 10 lines and lost 2;
  - its caller `MultiCommand.invoke` changed (+4 -4);
  - 0.37 s, Python's start included (one run, indicative: see the commands below).
- `changes src/click/shell_completion.py --since 8.1.6`: 3 commits and 3 symbols changed, the largest
  `BashComplete._check_version` (+7 -4).

An independent checker, `eval/changes/check.py`, recomputes each target's answer from one whole-tree diff, read
from its hunk headers only, and from every symbol's span, in plain loops.
- On click, every target: 0 differences on all 877 since 8.0.0 (2,118 entries) and all 86 since 8.1.6.
- On django, since 2024-07-01 (875 files changed, 3 of them renamed), 1,500 of 18,030 targets: 5 differed at
  first. 4 were route ids ending in "/" (`endpoint:ANY:/people/{param}/`), read as missing folders; this is fixed.
  The 5th was the label of an empty file: git pairs identical files differently under different pathspecs, so for
  a file empty at HEAD the checker treats "added" and "renamed" as one label. Reading the renames for that case
  found the moved-out case (a file moved out read as deleted), also fixed. After the fixes, the same window shows 0
  differences on 1,507 targets (4,548 entries): the 1,500 sampled, plus 7 more that a rename touches.
- A mutant that counts each line in the outermost symbol differs on 63 of 211 django targets.

17 spec tests on a shop with a six-commit history cover:
- a symbol's commits (`-L`, newest first, PR, reason, a mechanical one);
- its counts on today's lines;
- a changed callee listed, and a changed test counted;
- a new symbol;
- a moved file: only its edits count, its commits from before the move are listed, and under its old folder it
  is not "deleted" (each assertion fails on the code before its fix);
- a route whose id ends in "/" (it fails on the code that read it as a folder);
- a folder's commits, symbols and a file with no symbol;
- a date's window, and a date before the first commit;
- three kinds of bad `since`;
- an unknown target;
- an empty window;
- JSON;
- the CLI and the MCP tool giving the same answer.

How each number was made. click is at tag 8.1.7. django is at 8d9901c, the last commit on main before 2025-01-01.
Each graph is built from its checkout with `code-intel build --repo click --db graphs/click/graph.db` (and the same
for django).
- The checker:
  - `python eval/changes/check.py graphs/click/graph.db click 8.0.0`, and the same with `8.1.6`;
  - `python eval/changes/check.py graphs/django/graph.db django 2024-07-01 1500`.

  Given a maximum, the checker takes the targets evenly spaced through the sorted list (every 12th on django), and
  adds the folders and files a rename touches. So there is no seed. On django the renames add 7 targets the spacing
  missed, which gives 1,507. The window ends at HEAD, so django's 875 files and 18,030 targets hold for 8d9901c only.
- The mutant, `eval/changes/mutant.py`, replaces `changes._count` with a copy that counts each added line in the outermost
  symbol around it (`owners[0]` in place of `owners[-1]`), then runs the checker with the same arguments.
  - `python eval/changes/mutant.py graphs/django/graph.db django 2024-07-01 200` compares 211 targets (200 plus the
    renames' targets). 63 of them differ, exit status 1.
  - On click, `python eval/changes/mutant.py graphs/click/graph.db click 8.1.6` finds 9 of 86 differ, and with
    `8.0.0 20`, 10 of 20.
- The time: one run of `code-intel changes Context.invoke --since 8.0.0 --db graphs/click/graph.db --repo click`.
  It was timed with `/usr/bin/time -p` (wall time, Python's start included), on an Apple M5 Pro laptop shared with
  other jobs. Indicative, not a benchmark.
- Commits on the file and on the lines (Alternatives), in click:
  - `git rev-list --count 8.0.0..HEAD -- src/click/core.py` gives 62;
  - `git log -L732,783:src/click/core.py -s --format=%h 8.0.0..HEAD` gives 2. 732-783 is `Context.invoke`'s span
    in the graph;
  - `wc -l src/click/core.py` gives 3,042.
- The 21 test callers of `Command`: `tests_around` in `code-intel changes Command --since 8.0.0 --json`. Its
  `around` list is empty.
- git's date reading: `git rev-parse --since="garbage words"`, `--since=v8` and `--since=8.1.6`. Each prints
  `--max-age=<epoch>`: now, eight days ago, and a day in January 2006.

## Consequences

- One more opt-in tool, `changes`, and the CLI command `code-intel changes`.
- `why.parse_log` and `why.LOG_FORMAT` are public. A tool that lists commits reads them this way.
- The window ends at HEAD. A graph built from another state can be off by the difference.
- A merge's PR (found by `why` through the merge walk) is not looked up yet. Only a commit subject's own `(#N)`
  is used.
