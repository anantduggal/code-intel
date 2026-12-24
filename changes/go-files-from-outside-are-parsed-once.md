Changed

- A build of a Go project does less work to read the modules that it uses: a file of theirs was parsed again when any file of its package
  might name a type as Go names one of its own, and finding the bodies of functions, which are left out, tried each letter by itself.
