Fixed

- **Go: a program's own packages are no public API.** A review of a change to `gh` or `golangci-lint` warned of each exported name that changed, as if others imported it. A
  module that has a program and nowhere offers itself as a library promises only the packages that its texts or examples show by their import path, as `ollama/api`. A
  library that also ships a command is told of as before.
