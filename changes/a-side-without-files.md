Fixed

- **A change from or to a commit without files is reviewed.** Where a repository begins with an empty commit, `code-intel review` of the
  commit after it ended with a Python traceback. And a file marked `export-subst` is reviewed as it is stored, without the commit's id in it.
