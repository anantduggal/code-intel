# 0105. Suggest companion files from staged edits

**Status:** Accepted

## Context

Developers often change files with no static link between them. A command and its guide may move together even when neither imports the other. The graph's coupling view considers indexed Python pairs with repeated overlap. It cannot answer the same question for a mixed staged change in a fresh checkout.

## Decision

Add a read-only `companions` command. Query local first-parent history at a fixed HEAD for the entire change, rank unstaged candidates in the index and show the most recent supporting commit. Give small changes more weight, discount files that change frequently and label filename matches separately. Keep the command opt-in and return success even when suggestions exist.

## Alternatives

- Reuse only stored coupling edges. That would exclude documentation and require a build before staging.
- Rank files by recent edit count. This provides a control for how much a recommendation learns from the staged paths.
- Block the commit on a missing companion. History cannot tell whether a developer intentionally left a file alone.

## Evidence

The [file recovery check](../companions.md#reproduce-the-file-recovery-check) masks one path from real changes, excludes the commit being scored and compares the top three suggestions with two controls. A separate single-file control measures how often an intentional small change could trigger extra reading.

With full public histories, run these commands from the project root.

```sh
uv run python -m eval.companions.replay --click ../click --output click.jsonl
uv run python -m eval.companions.replay --rich ../rich --django ../django --output heldout.jsonl
```

The table gives hits in the first three files. Each bracket shows the paired 95% interval for the difference between companions and that control, in percentage points. We resampled ten-position blocks within each repository 10,000 times.

| Sample | Changes | Companions | Global frequency | Unweighted co-change |
|---|---:|---:|---:|---:|
| Click (development) | 24 | 13 | 9 [−4.35, +42.86] | 12 [−24.00, +29.17] |
| Rich | 25 | 7 | 8 [−21.43, +15.00] | 9 [−22.58, +7.41] |
| Django | 123 | 33 | 3 [+17.65, +31.53] | 28 [−1.74, +9.84] |
| Rich and Django (held out) | 148 | 40 | 11 [+12.75, +26.81] | 37 [−3.57, +7.64] |

The pooled gain over global frequency came from Django. The comparison with unweighted co-change was inconclusive. Of 189 held-out single-file changes, 159 got suggestions.

## Consequences

No graph schema, build, or server changes are required. Each invocation reads tracked filenames and a bounded number of commits. Cost grows with the number of paths and the size of those diffs. Squashing, renaming files and shallow clones can hide useful history. File matches still work without prior co-edits.
