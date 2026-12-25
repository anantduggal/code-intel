Fixed

- **`review` no longer says that a call on another type misses a Rust method that is gone.** `impl ToString for Part` went, and `review` named every
  `x.to_string()` in the files that take the module, of texts and numbers too. The graph says now of a call without a link what it is made on, and `review`
  leaves out the calls whose type is known, was the same before, and has no part in it that lost the method. `diff-impact` names them as before, as unclear.
  A method that a `#[derive(..)]` gives in place of an `impl`, as clippy asks for `Default`, is not gone either.
