Fixed

- `code-intel review` in a shallow clone gave a line to the commit that only formatted it when the commit that wrote it
  is not in the clone. Such a line now has no known author. A clone exactly as deep as the history is no longer taken
  for a cut one: a fix in the very first commit is found there too, and no note says that history is missing.
