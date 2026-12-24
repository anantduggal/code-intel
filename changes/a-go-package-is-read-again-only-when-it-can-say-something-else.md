Changed

- **After an edit of a Go file, only its own package is read again.** An update read what every Go file of the project declares, and hundreds of
  files of the modules that it uses, though nothing in them had changed. What reading a package gives is kept now under a key of all that
  it depends on, as in the build cache of the `go` command, and taken over as long as the key is the same.
  - Where the modules of a project are not on the machine, code-intel learns the names of their packages from the files that use them. Each
    file was parsed up to three times for that; now once, and in an update only the files that changed.
