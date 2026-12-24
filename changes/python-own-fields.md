Added

- **Python: who reads a field, and who sets it, to what.** Each field of a class is in the graph with its type and default, and each function
  that reads or sets it is linked, with the lines and the written values: `order.total = 4`, `order.total += 1`, `Order(4)`, `case Order(total)`.
  No type checker is needed for it.
