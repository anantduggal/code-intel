Fixed

- **A Rust symbol is found by the path that its crate gives it out under.** `callers` with `axum::Router`, which is written in `axum::routing` and given out by a
  `pub use`, said "No symbol named", to an agent as in the terminal. The path is followed as the compiler does it: through `pub use inner::total as sum`,
  `pub use inner as api`, `pub use inner::*`, through other crates of the workspace and a crate that `Cargo.toml` renames. `State::Open` finds its enum.
