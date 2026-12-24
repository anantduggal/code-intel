Fixed

- **Rust: a type written in a function belongs to that function.** Where two functions each write a `struct Wr;` with an impl, as tests do, the second one's
  methods were told dead, and a trait that it implements was credited to the first one's `Wr`. Names of types and traits written in a function, in an impl, a
  signature or a field, are now looked up in the function, in those around it, then in the module.
