Fixed

- **Rust: a field is found by its path, too.** `callers Price::cost` said that there is no such symbol, and `callers Price::rate`, where `rate` is a field and a
  method, left the field out. `Price::cost`, `crate::Price::cost` and `shop::Price::cost` answer as `Price.cost` does, in the terminal and for agents.
