Fixed

- **Rust: a review tells a field, a method and a function of one name apart.** A function `iter` was removed, and `aliases.iter()` was told as a call of it
  that will fail. Behind a dot stands a method if it is called and a field if it is not, and never a function.
