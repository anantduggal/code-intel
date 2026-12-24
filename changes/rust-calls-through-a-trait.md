Added

- **Rust: who calls a method through its trait.** With `for flag in FLAGS.iter() { flag.name_long() }` over `&dyn Flag`,
  `callers`, `impact` and `trace` of `<Threads as Flag>::name_long` show these calls, as possible ones. They showed none.
