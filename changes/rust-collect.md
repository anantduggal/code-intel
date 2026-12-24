Fixed

- **Rust follows calls on items collected into a vector with an inferred element type.** This also
  works for a vector inside a `Result` or `Option` when the iterator yields matching values.
