Fixed

- **Python: a type that is written with a variable uses the classes behind it.** After `Reply = Order | Item` a function with
  `x: Reply` used an outside module `Reply` that does not exist; now it uses `Order` and `Item`, so both know whom a change concerns. Also
  for `type Reply = ...`, `NewType`, the bound of a `TypeVar`, and through imports. A file in the syntax of a
  newer Python than the one that code-intel runs on (`type Reply = ...`, `def first[T](...)` on 3.11) is read in full, no longer only in part.
  Existing graphs are rebuilt once.
