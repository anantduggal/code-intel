Changed

- **An agent's answer is for the code as it is now.** Every tool call of the MCP server and every request of the explorer compares the
  graph with the files first, committed or not, and has it updated when they differ. They answered from the last build before,
  and did not say so. An answer waits for edits in Python, TypeScript and JavaScript. After an edit in another language, where an
  update takes long, it comes from the last build as before, and ends with a line that names the changed file.
  - A server starts in a project without a graph, as in a new worktree; the first question builds it.
  - The resource `repo://staleness` is gone, and `code-intel setup` no longer tells agents to rebuild the graph.
