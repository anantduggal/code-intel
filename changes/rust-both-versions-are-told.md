Fixed

- **Rust: a type, a function or a method that one file has twice, for two systems, is answered with both.** With `#[cfg(unix)] fn pick()` beside
  `#[cfg(windows)] fn pick()`, `impact crate::pick` named the users of the first alone and said that this was all. `callers`, `impact` and
  `context` now show each version with its own file, line and users, and `pick#2` means the second alone.
