Fixed

- **Python: a project in the syntax of a newer Python than the one that code-intel runs on is read in full.** On Python 3.11 a file with
  `type Reply = Order | Item` or `def first[T](...)` was read only in part: a name imported from it could lead to a module that exists
  nowhere, and what uses its definitions was not known to the check for dead code.
