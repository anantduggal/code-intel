Fixed

- **Rust: a trait of your project for a type of `web-sys` no longer slows the build down.** That crate has a module for each of its 1,700 types, and its list of
  `pub use` was read again for each of them, each time you named another type. It is read once now.
