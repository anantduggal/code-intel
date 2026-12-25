Fixed

- **Go: an update sees that a package arrived on which a library leans.** Where a library embeds a type of a package that was not on this machine, `callers` had the
  lines of that type to read until the next full build, also after the package had come into `vendor` or the download folder.
