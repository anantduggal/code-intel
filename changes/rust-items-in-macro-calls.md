Added

- **Rust: what stands in a macro call is read as the items that it is.** `cfg_fs! { pub mod fs; }`, `cfg_if! { if #[cfg(unix)] { .. } else { .. } }`,
  `pin_project! { pub struct Take<T> { .. } }` and `lazy_static! { static ref TABLE: T = make(); }` were a bag of words: no symbol, no caller, and the
  file of such a `mod` stood in no module. In tokio that hid more than half of all calls. A function that only a macro gets is suspected at most,
  never told dead.
