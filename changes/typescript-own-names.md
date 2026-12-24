Fixed

- **A TypeScript or JavaScript function that calls itself is no longer linked to another one of the same name.** In `const use = function f(n) { return f(n - 1) }` the
  call led to a different `f` of the file, as certain. The same held for a class written as a value, and for what a `namespace` exports: inside it, its own
  `f` is meant and not the one around it. Existing graphs are rebuilt once.
