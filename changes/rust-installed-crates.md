Fixed

- After an unrelated Rust edit, an update can now see when an installed crate used by an unchanged file
  disappears or finishes installing, including when switching Cargo homes. This keeps calls to trait methods in sync with a fresh build.
