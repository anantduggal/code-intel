Changed

- **`code-intel review` no longer warns that a change rewrites lines a recent fix wrote.** On 108 real changes it said so 36 times, and one was of use:
  the fix mostly stays in effect. The warnings `undoes-recent-fix` and `readds-fixed-code` are gone, and `description-why` no longer asks for the reason of
  a code fix either. Where a finding shows that something breaks, because a definition or an import goes or changes while other code uses it as it was, it says
  in one sentence which commit wrote that line, and when, if its subject speaks of a fix. `--rules-off` with one of the old names does nothing now, and is no error.
