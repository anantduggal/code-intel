Fixed

- **Rust: `pr` no longer says "will break" of a right call because another function of that name is called on its line.** In
  `Part::new(1, Vec::new())` the inner `new` was counted as a call of `Part::new` with too few arguments. The link of a Rust call says now where the
  called name stands, line and column. Each stored graph is built once more.
