Fixed

- **Python: a type in parentheses is the type.** `self.cart: (Cart | None) = None`, as Black writes a long type hint on lines of its own, gave no type, so
  calls on `self.cart` had no link; the same for a parameter, a variable and the result of a function.
