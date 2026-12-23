Fixed

- **`code-intel review` without the graph reads changes that are not committed yet as they stand.** With `--units
  --no-graph-context` it reviewed an empty new side without a word, and with `--package-contracts` it stopped with a traceback.
  `--plain` looked for callers in the last commit, not in your edit. Lines are now counted as git counts them there, also in a file
  with a form feed.
