Changed

- Rust updates can reuse the graph after a Cargo edit that leaves crate discovery and dependency lookup unchanged.
  If Rust files also changed, the update processes those edits as usual.
