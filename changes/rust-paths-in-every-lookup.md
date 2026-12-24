Fixed

- **A Rust symbol is found by its path, by the server's tools as by the terminal.** `callers` with `Price::rate`, as rustc and the docs write it, said
  "No symbol named" to an agent. `Price::rated` of `impl Rated for Price`, a method that only the trait writes, `Bag::<u8>::open`, `Price::new()` and
  `crate::cart::total` were found by neither.
