Changed

- **A commit that a test makes no longer starts git's own maintenance behind it.** The tests have one file of git settings, which switches it
  off; 19 files of the tests named an empty one, where git's defaults hold.
