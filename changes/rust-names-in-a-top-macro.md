Fixed

- **Rust: a function that only a macro call outside of any function uses is no longer told "confirmed dead".** A helper of
  `fuzz_target!(|data: &[u8]| { parse(data); });`, `criterion_group!(benches, sort)` or `proptest! { .. }` stood under dead code, though it runs.
  Such a call is read as one in a function is, and `callers` names the calls in it. What only the macro calls of a test module use is told as
  reachable through tests only. A local in a macro's arguments is no longer taken for the function of its name:
  `run!(let parse = |n| n; parse(1))` had a certain call to `fn parse`. And a call of a trait's function that an impl has for each type has its link:
  `Bytes::from_request(req, state)` with `impl<S> FromRequest<S> for Bytes` had none where the type of the first argument is known.
