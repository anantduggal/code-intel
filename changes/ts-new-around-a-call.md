Fixed

- **A project with a `new` between two calls builds again.** One line such as `Array.from(new Set(map(rows, (r) => r.id)))` in a TypeScript or JavaScript
  file ended the build in an `AttributeError` and left no graph.
