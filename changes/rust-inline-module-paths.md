Fixed

- **Rust files that an inline module with `#[path]` brings in belong to their crate.** With
  `#[path = "."] mod with_ring { #[path = "api/crypto.rs"] mod crypto; }` in a test file, calls of the tested
  library's functions in `crypto.rs` had no link.
