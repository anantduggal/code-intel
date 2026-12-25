Fixed

- **A Go file of another module that has a declaration above its imports does not end the build.** Go refuses such a file, but it can lie in
  `vendor`. The project around it is built.
