Fixed

- **Python: a call on an item of a list that your code writes out or fills is found.** After `args = [p for p in params if isinstance(p,
  Argument)]`, `for arg in args: arg.show()` had no link, so "who calls `Argument.show`" left it out. The same for `[Cart(), Cart()]`, a
  list that begins empty and gets its items by `append`, a set, the values of a dict, `a, b = Cart(), Bill()`, and a list that a field
  holds. An `isinstance` in a comprehension says what its variable is, as in an `if` statement. Existing graphs are rebuilt once.
