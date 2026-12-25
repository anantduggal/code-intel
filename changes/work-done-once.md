Changed

- **The second question to a running server is faster than the first.** `callers`, `impact` and `sites` did the same work for each question: they read the
  graph's list of files and words, and took the stamp of every file a second time. A server now keeps what it read from a graph until the next one is
  there, and takes each file's stamp once for a question. `impact` no longer opens a file where the graph has a link for each place of the name. An edit,
  a new file or another branch is in the very next answer, as before.
