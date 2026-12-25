Fixed

- **Rust: a call that is compiled on Unix alone is not linked to the Windows function.** With two functions `open()`, one under `#[cfg(unix)]` and one under
  `#[cfg(windows)]`, the statement `#[cfg(unix)] open();` had a certain link to both, and so had a whole function under `cfg(unix)`.
