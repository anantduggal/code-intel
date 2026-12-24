Fixed

- **Rust: the functions that `#[serde(with = "module")]` names are in use.** serde's derive calls `serialize` and `deserialize` of that module, and both were
  told dead. They are alive now, with the field's place as the reason, and each only where the type derives its trait.
