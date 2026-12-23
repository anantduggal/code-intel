Fixed

- **Python: who uses a class as the type of a field or a variable.** `customer: Customer` in a dataclass had no link to `Customer`, so a change
  of `Customer` did not reach `Order`. So had no annotated variable, and no function inside another. Existing graphs are rebuilt once.
