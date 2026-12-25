Fixed

- **A review no longer ends at a file whose name is no UTF-8.** An old test file can have such a name. On a Mac, whose disk cannot hold it,
  the review stopped with "Illegal byte sequence"; where the change itself touched the file, it stopped on every system. On a Mac that file
  alone is left out now, as by git's own checkout, and is named; what the change says of it is reviewed.
