Changed

- **An answer on the command line is for the code as it is now.** `callers`, `impact`, `prepush` and every other question compare the
  graph with your files first, saved or committed, and update it when they differ. They answered from the last build before, with
  a note at most. A project without a graph gets its first one at the first question, in `~/.cache/code-intel`. This holds for several `[[repos]]` too.
  - `build --wait` waits for a build that runs, instead of ending with exit code 3. A build keeps its options beside the graph.
  - `plan --json` has no `staleness` any more, as there is nothing to say there.
