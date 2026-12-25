Changed

- **An answer about a Python field, or a variable of a module, knows where in the line the name stands.** In `return total(self.total)` nothing told the field from the
  function of that name: the link had the line alone. Each place has the column of the name now, also in `Order(total=4)`; a value that gets in by its position,
  `Order(4)`, has its line. Existing graphs are rebuilt once.
