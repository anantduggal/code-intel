Fixed

- **Rust: a name from an inner block is not used after the block.** `{ let o = Key; .. } o.id()` was shown as a call on `Key`,
  and after `if quiet { let close = 1; .. }` a later `close()` had no link, so a function that runs could be told dead. In
  `map.retain(|_, order| order.id() > 1)` the `_` counts as a parameter, so `order` has its own type and not the key's.
