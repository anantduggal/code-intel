Fixed

- **A question leaves the project alone.** Each one had git write `.git/index` again, so a `git add` or `git commit` at the same moment
  could fail with "Unable to create index.lock: File exists". And git started what the project's settings name: the program of
  `core.fsmonitor`, a filter such as Git LFS, a hook on index changes. A question does none of that now, nor does a build or the hook
  of a Grep.
  - What compares the open files (`detect_changes`, `diff-impact`, the explorer's changes, a report on a pull request, a review of
    uncommitted changes) leaves the index and starts no hook either. A filter runs there still, for only it can say whether a file that
    was touched is another one.
