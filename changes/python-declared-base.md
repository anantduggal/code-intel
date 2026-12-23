Fixed

- **Python: a call on a value declared as a base class reaches the methods of its subclasses, wherever the type stands.** For
  `load() -> Store`, `load().save()` led to `Store.save` only, so nobody seemed to call `Disk.save`. The same held for a field, a
  property, an item of a list, a loop and a chain; only a parameter had both links.
