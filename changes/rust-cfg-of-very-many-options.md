Fixed

- **Rust: a build no longer ends at a `cfg` with about 500 options or more.** Whether two `cfg`s hold together was worked out one option inside the
  other, as deep as there are options, and Python stops that at a limit.
