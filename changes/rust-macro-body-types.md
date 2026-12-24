Fixed

- **Rust: `callers` of a type names the macros whose body builds it or takes it apart.** Add a field to a struct that a `macro_rules!`
  builds, and the compiler stops in the macro's body: that line is in the answer now. The name is looked up where the macro is used, as
  rustc does, so of two types of one name the right one is meant.
