Fixed

- **`code-intel dead` asks each language what a test is.** In Rust that is `#[cfg(test)]`, `#[test]` and the `tests` folder beside `src`, in Go a
  file `*_test.go`. Before, a Rust file `src/test_seeder.rs` or a folder `src/spec/` or `test/` with ordinary code counted as tests: what only
  it uses was "only reachable through test files", and what nobody uses in it was missing from the list.
