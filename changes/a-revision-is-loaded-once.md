Fixed

- **The server and the explorer load a new graph once.** Now and then a running server read a graph a second time: any new time stamp of
  the file `CURRENT` counted as a new graph, also where it named the graph that was already loaded.
