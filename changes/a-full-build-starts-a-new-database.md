Fixed

- **A full build starts with a new database file.** After an upgrade, or when an update fell back to a full build, the last
  graph's file was emptied and filled again, and what it had held stayed inside. Your next build is a full one, also with
  `--incremental`.
