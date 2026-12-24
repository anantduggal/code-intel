Fixed

- **Rust follows calls through functions and methods created by local macros.** A macro that
  writes a getter returning `Item` now lets `getter().price()` reach `Item::price`.
