Added

- **`callers` of a Rust type names who builds it and who takes it apart.** `Twig { x: 1 }`, `Leaf(1)`, `.map(Leaf)`,
  `Kind::Named { .. }` and the patterns in `let`, `match`, `if let`, parameters and `matches!` count, with their lines,
  also inside `tokio::select!` or `json!`. Add a field, and the compiler stops at these places, unless they say `..`.
  Before, none of them was in the answer. A place in a macro that stands outside a function
  (`thread_local! { .. }`) or in the body of a `macro_rules!` is not named.
