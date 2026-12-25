Fixed

- **Rust: more calls lead to the method that runs.** `Boxed::go(&b)` and `<Boxed as Build>::make()` no longer lead to an impl that is for
  `&Boxed`, wherever it stands. `Box::new(boxed).mark()` leads to an `impl Mark for Box<Boxed>`, where there is one, and not to the method of what is
  in the box. `(*&mut out).go()` is the value's own method, not that of its `Deref` target. `(&v).go()` leads to the trait's own `go` where
  `impl One for &Boxed {}` leaves it out and only `impl One for &mut Boxed` writes one. `Cache(1u16)` and `Slot { of: n }` say their type arguments,
  so an impl for `Cache<u8>` alone is not meant; where nobody here can say them, each method that it can be is a possible call.
