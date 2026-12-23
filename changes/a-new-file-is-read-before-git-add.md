Changed

- **A build reads a new file before anybody has run `git add`.** It read only what git tracks, so the calls in a file just written were
  missing from every answer. What git ignores is still left out. `.code-intel/` has a `.gitignore` of its own now, so git and the
  build leave the graph itself out.
