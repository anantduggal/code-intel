# Check for companion files

A source change can leave a test, an example or a guide out of date. Run this before you commit.

```sh
code-intel companions
```

By default the command reads staged paths. Pass repository-relative paths to explore a change before staging it. Use `--repo` to select a checkout, `--limit` for 1 to 20 suggestions (default 3), and `--json` for scripts. Local Git is enough. No graph build, account or service is required.

For example, in a clean Click checkout at `874ca2bc1c30`, run

```sh
code-intel companions src/click/shell_completion.py
```

```text
Files to check (500 commits at 874ca2bc1c30). Suggestions only.
  'tests/test_shell_completion.py'
    6 shared changes with ['src/click/shell_completion.py'] · git show --stat e002dbc40ceb
    Similar filename to ['src/click/shell_completion.py']
  'docs/shell-completion.rst'
    2 shared changes with ['src/click/shell_completion.py'] · git show --stat 6e1f6d3052b6
    Similar filename to ['src/click/shell_completion.py']
  'CHANGES.rst'
    16 shared changes with ['src/click/shell_completion.py'] · git show --stat 6e1f6d3052b6
```

For a shorter checklist, use `--min-shared 2` to require at least two prior shared changes. This filters candidates before applying the limit, so a filename match alone cannot fill a slot.

Inspect the cited diff to decide if the same reason applies today. A shared change counts once if it includes the suggestion and any of the listed sources. The example identifies the latest such change. A filename match alone has zero shared changes and a null example in JSON.

## What gets counted

- The candidate list comes from the index. Already staged paths and the paths you asked about are excluded. A file with unstaged edits may still appear. No files are modified.
- The window covers up to 500 commits from HEAD along the first parent. Merges count as one diff against their first parent. Root snapshots and changes touching more than 20 paths cast no votes. A rename counts as a deletion and an addition.
- A shared change of size *n* contributes 1 / (*n* − 1). Divide the total by the square root of one plus the candidate’s edit count in eligible changes. This discounts files that appear everywhere.
- Add one point for matching stems shared by at most eight candidate files. Ignore case, the final extension, differences between hyphens and underscores, and a leading `test_` or trailing `_test`. Break ties by more shared changes, then path.

These are inspection hints. A single-file change can still attract suggestions, while a new or shallow repository can miss real dependencies. An empty result or a successful exit says nothing about whether your change is complete. For callers and tests reached through code, use `callers` or `tests-for`.

## Reproduce the file recovery check

From the project root with full public Git histories in adjacent directories, use fresh output filenames.

```sh
uv run python -m eval.companions.replay --click ../click --output click.jsonl
uv run python -m eval.companions.replay --rich ../rich --django ../django --output heldout.jsonl
```

The script pins each history. Click is the development set. For each of the latest 300 first-parent positions, keep single-parent commits that only modify 2–10 existing paths. Hide one uniformly from the sorted paths with seed 105 per repository. The visible files simulate staged changes. Candidates come from the parent tree and all three rankings use only the preceding 500 positions. Count a hit when the hidden file is among the first three suggestions. Abstentions count as misses. Count suggestions on pure single-file edits separately.

Compare with global edit frequency and unweighted counts of changes touching any visible file. Both controls use the same bulk filter and path exclusions. Paired 95% percentile intervals resample blocks of ten adjacent positions within each repository, with 10,000 draws and seed 105. This measures recovery of files people actually changed. It cannot establish how many omissions would have caused bugs.

## Look for identifiers in staged edits

Use this option when a change introduces a connection that past commits may have missed.

```sh
code-intel companions --identifiers
code-intel companions --identifiers --json
```

Stage the lines you want checked first. This mode takes no named paths, requires the default `--min-shared 0` and accepts `--limit` from 1 to 3. A smaller limit truncates the final list. JSON adds `identifier_matches` to each suggestion. This counts distinct shared words. The command does not print the words or changed lines.

The extra scan reads regular files from HEAD, ignoring unstaged contents, symlinks, files containing a zero byte and files larger than 1,000,000 bytes. It can be expensive on a large tree. Use a full local checkout. Partial clones may need missing Git objects.

1. Take words from added and removed lines and hunk headings in the staged diff. Use case-sensitive ASCII names of at least five characters, starting with a letter or underscore. Comments, strings and prose count too.
2. Keep words appearing in 1 to 32 candidate files. Each contributes one point divided by the number of those files. Rank by total score, breaking ties by path.
3. Keep the first two history and filename suggestions when available. Keep the third too if it appears in the first three word matches. Otherwise fill open slots from those word matches, skipping duplicates, then fall back to the remaining history suggestion.

### Reproduce the identifier comparison

```sh
uv run python -m eval.companions.identifiers --click ../click --output dev-words.jsonl
uv run python -m eval.companions.identifiers --rich ../rich --django ../django --output heldout-words.jsonl
```

Use the same masks on Click for development. For Rich and Django, start 800 first-parent positions before each original pin so the new sample precedes the original evaluation windows. Use the same masking and interval rules as above. Only the visible paths contribute changed lines. Scan the parent tree for matches. The replay scans each parent separately, which can take longer than the original experiment's incremental index.

In the [identifier experiment](decisions/0106-staged-identifiers.md#evidence), the combined list recovered 63 of 202 hidden files, up from 41. It also suggested files on 184 of 188 single-file edits, up from 166. Use this as an optional checklist when extra reading is worthwhile.
