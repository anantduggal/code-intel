Changed

- **The tests of a running server wait for no time that passes.** Whether a new graph is loaded by itself is awaited as an event, on
  revisions without a graph, in place of a sleep and full builds. Nothing changes in how code-intel behaves.
