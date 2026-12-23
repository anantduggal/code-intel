Fixed

- **Python: who uses a class as a type, however the type is written.** `"Order"` in quotes, `t.Optional[Order]` after `import typing as t`,
  `shop.Box[Order]` and the arguments of a `Callable` had no link to the class. A private class that is a type only in quotes was dead.
