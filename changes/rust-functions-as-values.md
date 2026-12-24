Fixed

- **`code-intel dead` no longer names a Rust function that is handed on as a value.** `Some(done::<u8>)`, `callback as *const ()`, the last
  expression of a function, a match arm, `const F: fn() = start;`, `S { callback }`, `vec![callback]`: in these forms, most of them callbacks
  for C, the function was listed as confirmed dead. Now a function is in use wherever the language has an expression, in the tokens of a
  macro, and by a path in an attribute (`value_parser = super::port`). A local variable of the same name keeps nothing.
