# 0106. Use staged identifiers to suggest companion files

**Status:** Proposed

## Context

[Companions](0105-companion-files.md) can miss files that rarely change together. Among 85 held-out edits with no eligible prior co-edit between the visible files and the hidden file, history and names recovered only five. The staged diff can reveal a connection through a name shared with a test, a guide or another implementation.

## Decision

Add `companions --identifiers` for staged edits. Score files from HEAD by uncommon words shared with added lines, removed lines and hunk headings. Keep the first two history suggestions and a third that both methods rank in their top three. Fill other slots from the highest scoring word matches, skipping duplicates. Return up to three files. Include counts without exposing the words. Keep the default output unchanged.

## Alternatives

- Rely on identifiers alone. This recovered more files than the default but lost some history hits. We cannot establish that combining the signals beats identifiers alone.
- Always replace the third choice. On Click development data this lost three changelog hits even though both shortlists contained that file.
- Enable the scan by default. It reads file contents across the repository and suggests extra reading on nearly every single-file edit.

## Evidence

Run the [masked comparison](../companions.md#reproduce-the-identifier-comparison) with full public histories.

```sh
uv run python -m eval.companions.identifiers --click ../click --output dev-words.jsonl
uv run python -m eval.companions.identifiers --rich ../rich --django ../django --output heldout-words.jsonl
```

The experiment cached word locations across parent trees. The reproduction command uses the live scanner on each parent. Each hit means one hidden file recovered in the first three suggestions.

| Sample | Edits | History and names | Identifiers alone | Combined |
|---|---:|---:|---:|---:|
| Click (development) | 24 | 13 | 9 | 15 |
| Rich | 49 | 11 | 12 | 16 |
| Django | 153 | 30 | 40 | 47 |
| Rich and Django (held out) | 202 | 41 | 52 | 63 |

Against the default, the combined list gained 24 hits and lost two, both in Django. The difference was +10.89 percentage points with a paired 95% interval of [+6.28, +15.57]. Against identifiers alone the difference was +5.45 points [−0.48, +11.11]. Intervals use 10,000 resamples of ten-position blocks within repositories. With no eligible co-edit, the combined list recovered 17 of 85 files. On 188 held-out single-file edits, suggestions rose from 166 to 184.

## Consequences

No migration or graph build is needed. The optional scan reads a tree listing and batches regular blobs by size. A large checkout can make this expensive. Common prose and repeated names can mislead. Recovery measures agreement with recorded edits and cannot establish whether a developer needed to change another file.
