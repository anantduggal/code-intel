Fixed

- **Rust: a type that a glob inside a function brings in is the one Rust means.** In `fn total() { use model::*; let p: Pt = load(); p.show() }`
  the call of `show` had no link, and where the module has a `Pt` of its own, it led to that one's `show`, which never runs there. A `use` in a
  function now holds in the block it is written in.
