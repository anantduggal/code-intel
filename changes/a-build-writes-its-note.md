Changed

- **The first question after `code-intel build` no longer compares the project with the graph.** It compared every file with what the build had just read. In a
  Go project of 1,600 files a new server's first `impact` came after 1.3 s and now after 0.5. The build itself notes what it was made of, also
  `build --incremental` in a hook of git, after a commit, a merge or a pull. A build takes 0.05 to 0.2 s longer for it. An edit is in the very next answer,
  as before.
