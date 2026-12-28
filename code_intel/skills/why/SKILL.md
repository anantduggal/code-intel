---
name: code-intel-why
description: Explains why code is written the way it is, from the commits, PRs and issues behind it. Use before changing code whose purpose is unclear, or to check a workaround is still needed.
---

# Why is X this way: cited history first, then the code

**Rule:** give only reasons you can cite (a commit, PR, issue or `path:line`).

## Steps

1. `code-intel why <X>`: the commits, PR and issue numbers, and stated reasons behind X's current lines, each
   cited from git history and comments. Git may fetch missing file contents in a partial clone.
   For a large symbol, `--budget 800` keeps it short.
2. Read the cited commit messages or lines that explain the behaviour you are asking about
   (`git show <sha> -- <path>` for one commit's change).
3. If the reason names a condition (a bug, an old version, a platform), check whether it still holds, with
   `code-intel sites` for the code paths it mentions or a Grep for the version or flag.
4. **Answer** with the reason and its citation (commit, PR, issue or `path:line`). Say "no stated reason found"
   when the history gives none: do not invent one.

## Before you answer (gate)
- [ ] Every reason you give has a citation from step 1 or 2.
