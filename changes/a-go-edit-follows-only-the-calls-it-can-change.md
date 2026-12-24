Changed

- **After an edit of a Go file, only the calls that it can change are followed again.** `code-intel build --incremental` and a review
  followed the calls of every Go file after each edit. Now they read again what all Go files declare, compare that with the last build,
  and follow calls only in the edited files and in those that use a name which means something else now. All other links are taken
  over. The graph is the one that a full build makes.
  - After a change of `go.mod` or `go.work`, all Go files are done again, as before.
