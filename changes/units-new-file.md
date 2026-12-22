Fixed

- `code-intel review --units --no-graph-context` left out a new or deleted Python file that holds only functions and
  classes, as if it held only comments: for the side that it does not have, git was asked for an empty path and answered
  with a list of files.
