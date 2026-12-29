Fixed

- **Rust: a build ends also where a crate that you use has modules that hand each other on.** With `opendal`, a trait of your project for one of its types was
  enough, `impl Named for opendal::services::Azblob`: `code-intel build` did not end, for it followed each way through the crate's `pub use …::*` anew.
