Fixed

- **`impact` and `callers` name each line that hands a function on, whatever other lines there are.** After `const up = new Upload()`, the line
  `up.pipe(res)` was left out as soon as another file had a line such as `{ upload: Upload }`. And a project's own function called `isinstance`,
  `issubclass` or `callable` is no longer taken for Python's.
