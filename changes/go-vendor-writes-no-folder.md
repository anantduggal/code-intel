Fixed

- **A second review of a Go project with a `vendor` folder no longer writes out both commits.** Where the graphs of both commits were
  in the cache already, a review still wrote all files of the two into a folder and deleted them at the end, only to look into
  `vendor`. It now reads that from git.
