Added

- **Python: who reads a field, and who sets it, to what.** With the type checker (`CODE_INTEL_CHECKER=1`), each field of a class is in the
  graph with its type and default, and each function that reads or sets it is linked, with the lines and the written values:
  `order.total = 4`, `Order(4)`, `Order(*row)`, `case Order(total)`. Without the checker nothing changes.
