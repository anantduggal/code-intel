Fixed

- **Communities and TypeScript nodes no longer depend on one project's folder names.** A community of files below a folder
  named `example/services` was named without it, and so missed the description in that folder's AGENTS.md. TypeScript
  nodes below `packages/app/src` carried a `layer` (L0 to L8), of which only the search text of components and hooks
  took a word such as `L5`; it is gone. Existing graphs are rebuilt once, by the next build or update.
