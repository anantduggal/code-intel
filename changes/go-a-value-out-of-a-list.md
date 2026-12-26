Fixed

- **Go: a call on a value out of a list has its link, also where a name stands in the brackets.** `grid[p.x][p.y].Draw()` and `handlers[n](c).Close()` had none, nor had what is handed to
  such a function: the grammar takes the brackets for type arguments, as in `Box[T]`, and the type of the value was lost with all that stands behind it.
