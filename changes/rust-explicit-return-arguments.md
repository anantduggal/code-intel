Fixed

- Rust callers and impact now find more calls on values returned by generic functions and methods. For example, after
  `let Some(item) = input.downcast::<dyn Child>() else { return };`, a call to `item.title()` can reach the trait that declares it.
