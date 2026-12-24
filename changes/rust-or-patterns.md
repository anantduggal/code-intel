Fixed

- **Rust: a name that both sides of a `|` in a pattern bind has its type.** In `Self::Default(route) | Self::Service(route) => route.call(req)`
  the call had no link, so `callers` left it out.
