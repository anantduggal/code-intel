Fixed

- **`tests-for` runs JavaScript and TypeScript tests the project's own way.** It printed a command for vitest or jest, also where
  the project tests with node, mocha, bun or a runner of its own. Now it is the project's `test` script. The chosen files are named
  only where the program that gets them takes test files; elsewhere a file with `node:test` runs by itself, or the line says that
  the whole script runs.
