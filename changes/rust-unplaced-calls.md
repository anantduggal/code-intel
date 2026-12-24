Fixed

- **Rust: a method is told dead only where no call can mean it.** In `unsafe { node.as_ref().unlink() }` the type of `node` is often not known, so the call has
  no link, and `unlink` was told dead though it runs. It is `suspected` now, with the place of the call as the reason. Values in `LazyLock`, `LazyCell` and
  `NonNull` have their type, so calls on them have their link.
