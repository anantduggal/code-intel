Changed

- **The graph is in one file, `graph.db`.** `graph.pickle`, a second copy of it that every update read and wrote whole, is gone.
  An update reads the graph from the database and changes the rows that differ. A pickle can name any function and have it
  called when it is read; nothing in `.code-intel` can now.
  - Your next build builds the graph once in full.
  - For code that imports it: `code_intel.graph_diff.load_graph` reads a stored graph; `KnowledgeGraph.serialize` and
    `deserialize` are gone. The manifest has no `symbol_names` and no `pickle_checksum`.
