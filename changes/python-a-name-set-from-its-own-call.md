Fixed

- **Python: a build ends where a name is set from its own call.** `task = task().then`, also in a loop, by two names in turns or in a field, ended the build with
  `RecursionError: maximum recursion depth exceeded`, and the repository got no graph. Such a name is followed as far as any other chain now, and then left.
