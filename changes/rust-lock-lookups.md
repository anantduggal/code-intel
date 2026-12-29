Changed

- Updating an unrelated package in `Cargo.lock` can now leave Rust calls in place. The update checks which versions,
  sources and dependencies the Rust reader used, including lookups that found nothing.
