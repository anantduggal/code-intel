Fixed

- **A review no longer ends at a file whose name the disk cannot hold.** On a Mac that is a name that is no UTF-8, as an old test file can
  have one: the review stopped with "Illegal byte sequence". That file alone is left out now, as by git's own checkout, and is named.
