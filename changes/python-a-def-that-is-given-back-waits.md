Fixed

- **Python: every build ends again.** Where names are set from their own calls (`up = node.parent`, then `node = up()`), a build could stop with
  "maximum recursion depth exceeded", and a build of files with many such names could go on without an end. A function that a function gives
  back is not followed for now, so calls through one have no link until that comes back.
