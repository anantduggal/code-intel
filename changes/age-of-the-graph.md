Fixed

- Every answer of the MCP server says how many commits the graph is behind the repository, also for commits made while the
  server runs. Until now none did: the server looked for the commit of the build in a file that no build writes. The
  commands and `repo://staleness` say the same, from one source, and so does the agent hook, once for each project; with
  `--json` the line is the field `staleness`. A command that does not find a symbol says it too, since the symbol may be
  newer than the graph. Where nobody can count, as in a shallow clone, the two commits are named. Of a graph of several
  repositories (`[[repos]]`) each is compared with its own commit, which the build now records.
