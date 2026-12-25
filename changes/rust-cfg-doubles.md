Fixed

- **Rust: a call by a name that means one thing on Unix and another on Windows leads to both.** With `#[cfg(unix)] use unix::open;` beside
  `#[cfg(windows)] use windows::open;` one of the two had all the calls, and the other was told dead with everything it calls. The same holds for two globs, two
  `mod`s of one name, a definition beside a `use` or a glob, and the methods of a type behind such a name.
