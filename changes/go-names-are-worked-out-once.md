Changed

- A build of a Go project works out what a type is made of, which package a name belongs to and whether a type is an interface once, not
  at every place that asks. The graph is the same.
