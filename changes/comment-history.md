Fixed

- `build --enrich` reads a file's comment history once and keeps each comment with its source line, including in edited files.
  A non-UTF-8 author or source line no longer stops the remaining files.
