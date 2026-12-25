Fixed

- **What a call returns can be called itself, in TypeScript and JavaScript.** After `const run = compose(all)`, the result of `run(context)` has its type, and so
  has that of `make(1)(2)`; a callback that is handed to such a function has the types it is given: `define({ ... })((c) => c.json(1))`. So `callers` and
  `impact` name the calls on these values, too. A function in a constant with a written type takes and gives what that type says. A result that is
  written as the type of a parameter, `(e: T): typeof e`, is what the call hands in. Existing graphs are rebuilt once.
