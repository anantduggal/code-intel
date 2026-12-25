Fixed

- **`code-intel dead` no longer names a Rust function that is handed on as a value.** `Some(done::<u8>)`, `callback as *const ()`, the last
  expression of a function, a match arm, `const F: fn() = start;`, `S { callback }`, `vec![callback]`: in these forms, most of them callbacks
  for C, the function was listed as confirmed dead. Now a function is in use wherever the language has an expression, in the tokens of a
  macro, and by a path in an attribute (`value_parser = super::port`). A local variable of the same name keeps nothing.
  - **`code-intel dead` asks each language what a test is.** In Rust that is `#[cfg(test)]`, `#[test]` and the `tests` folder beside `src`, in Go a
    file `*_test.go`. Before, a Rust file `src/test_seeder.rs` or a folder `src/spec/` or `test/` with ordinary code counted as tests: what only
    it uses was "only reachable through test files", and what nobody uses in it was missing from the list.
