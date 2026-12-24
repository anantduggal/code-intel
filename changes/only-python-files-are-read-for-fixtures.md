Fixed

- **Files of other languages are not read as Python any more to find pytest fixtures.** In a project with Python and Rust, each Rust file with an
  attribute such as `#[inline]` whose name also stands in front of a `=` was given to Python's parser.
