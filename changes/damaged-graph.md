Fixed

- A stored graph with a file that was cut off, written over or removed is mended by the first question after it, and by
  `code-intel build --incremental`. Until now questions failed, or missed callers without a word, and the build said that the graph is
  current. Each build keeps the digests of its files beside them (`sums.json`). A graph from an earlier version is current until its next build.
