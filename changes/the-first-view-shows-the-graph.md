Fixed

- **`code-intel explore` shows all of the graph on its first view.** A small project opened on an empty sky and "No communities in this
  graph yet. Run `code-intel build` first", though it had just been built: only communities of three and more were drawn. What is in
  none of them is drawn now, too, by name with its file and calls, or as the files or folders that hold it when there are more than 80.
  A graph without a function or class says what the build looked at and why nothing came of it.
