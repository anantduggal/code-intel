Fixed

- **A TypeScript or JavaScript project with a long list builds fast again.** For each object in a list the whole list before it was read, so
  a file of seeds or translations with twice as many rows took four times as long. The place of an element is asked for only where a tuple's type
  needs it.
  An element behind a spread one, `const rows: Row[] = [...old, { run: (x) => x.go() }]`, has the type of the list now, and one behind a hole,
  `[, second]`, its own place in a tuple. Existing graphs are rebuilt once.
