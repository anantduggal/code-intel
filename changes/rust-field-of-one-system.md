Fixed

- **Rust: a field that only the Windows version of a type has shows who reads and who sets it.** With `#[cfg(unix)] struct Handle { fd }` beside
  `#[cfg(windows)] struct Handle { raw }` nobody was named for `Handle.raw`, and `handle.raw.close()` had no link to `close`: a value was asked for the
  fields of the first version alone.
