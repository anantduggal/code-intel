Fixed

- **A TypeScript type that only has another name is no change for who calls the function.** `wrap(id: string)` that becomes `wrap(id: Id)` with
  `type Id = string` told every caller "the type of `id` changed", and an alias in the result "its return type changed". The two are read as
  types now, through aliases, what is given to their parameters and, for a parameter, interfaces, also from another file. What changed in the
  type itself is listed there, not at each function that names it. The same for an object that gets a key which can be left out, with a comment
  above it: the comment was taken for a key that has to be there.
