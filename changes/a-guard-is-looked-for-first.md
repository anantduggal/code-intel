Changed

- **A Python project builds faster.** For each call on a name the build walked every statement above it to see whether the name was bound again,
  also where no `isinstance` test stood there. It now looks for the test first. Whole builds took about a quarter less processor time in a
  project of 1,379 files; the graph is the same.
