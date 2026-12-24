Fixed

- **Rust counts `_` and `..` in a tuple pattern.** After `let (_, b) = pair;` a call on `b` was linked to a method of the
  first element's type. Behind `..`, and in `for (_, x) in items.iter().enumerate()`, such a call had no link.
