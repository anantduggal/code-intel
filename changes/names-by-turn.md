Fixed

- **A line added above a TypeScript function no longer renames it.** Where a name stands more than once in a file, the id of each
  further symbol held its line, `run#75`; it holds its turn now, `run#2`. So a comment at the top of a file changes no symbol below it, and an update
  leaves their links alone. Existing graphs are rebuilt once.
