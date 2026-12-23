Changed

- **`build --incremental` has nothing to do when the uncommitted edits are in the graph already.** It went by "git says clean", so
  with any uncommitted edit each run built an update again. It compares the files with what the graph was built from now. An edit
  undone finds the graph from before it, without a build.
