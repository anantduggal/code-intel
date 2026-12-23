Fixed

- **Graphs of several projects can lie in one folder.** With `build --db graphs/one.db` and then `--db graphs/two.db`, a question on
  `one.db` got the search, the project and the settings of `two.db`, and `build --incremental` built everything again. Each name
  has a folder of its own now, `graphs/one.db.code-intel/`. `graph.db`, the default name, stays where it is.
  - Graphs that are there are found, and the next build moves them.
