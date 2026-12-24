Changed

- **The Grep hook (`setup --grep-hook`) answers for the code as it is now.** The first Grep after an edit waits until the graph is up to
  date. Callers in its answer came from the last build before. It waits for edits in Python, TypeScript and JavaScript.
