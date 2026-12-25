Changed

- **A line more in `go.mod` no longer builds all of Go anew.** After `go get`, an update of GitHub's CLI took 14 seconds, whatever the line said. Now Go
  asks its settings again and takes over all that has the same answers: for a module that no file imports, no Go file is read. Another name of the module,
  another version of one that is imported, another Go release or a `vendor` folder still bring what they change.
