Changed

- **The graph is stored in SQLite instead of Kuzu.** Kuzu is no longer maintained. An update after an edit of a Python or
  TypeScript file needs less time and memory, `impact` on a symbol with thousands of dependents answers sooner, and the file `graph.db`
  is less than half as big.
  - A graph from an older version is built anew once, by your next build or your next question, whichever comes first. Where its
    project is not on the machine, as in a container that only serves the graph, it is read once from the files beside it.
  - Start agent sessions and servers again that are open during the upgrade. If you go back to an older version, run its
    `code-intel build` once: it cannot read a graph that this one wrote.
  - The page of `code-intel explore` no longer sends queries. It asks for what it shows by name.
  - A graph can be read from a folder that nobody can write to.
  - The tool `cypher` is now `sql`: ask it with a SELECT over the tables CodeNode and CodeRelation (source_id, target_id, type,
    confidence). `CODE_INTEL_TOOLS` with `cypher` in it serves `sql`. `code-intel setup` writes the new name into your rules files,
    `code-intel setup --review` into the review agents, too.
  - The package `kuzu` is no longer installed.
  - For code that imports `code_intel.db`: `KuzuAdapter` is now `GraphStore`, and its `query` takes SQL.
