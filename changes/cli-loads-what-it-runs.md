Changed

- **Small commands start faster.** `code-intel` loaded the libraries of all its commands for each of them, also for `--help`. Now
  a command loads only what it needs.
