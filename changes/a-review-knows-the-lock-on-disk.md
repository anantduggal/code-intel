Fixed

- **Rust: a review knows the versions you build with, also where git ignores `Cargo.lock`.** Many libraries leave theirs out of git, and a review
  took its files from git alone: it could not say what a type of another crate has, so calls that run the crate's own method stayed possible uses of yours, and calls that surely run yours were only possible ones, too.
  Now the `Cargo.lock` in your folder is read where git has none, for commits and for your open edits, where it has all that the `Cargo.toml` files under review ask for
  (the project's own packages, too), each crate from crates.io, no `[patch]` changes one, and cargo has the source here of each crate that a package names and each build needs.
  A review also sees now that an installed crate is gone after an edit elsewhere, with a `Cargo.lock` in git, too: one that updated its graph
  after an edit in another Rust file forgot which installed crates the calls that it kept were judged by, and the next review went on as if such a crate
  were still there.
