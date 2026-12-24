Fixed

- **A build with a Python file that no Python can read is as fast as before.** Such a file, a template or a linter's test data, was parsed about
  125 times instead of once; a project with many of them took seven times as long to build.
