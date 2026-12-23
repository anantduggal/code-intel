Fixed

- **A Go name that still means the same to those who use it is no longer called "removed but still used".** A Go name belongs to
  its package, which is all files of a folder: `type Order = Purchase`, `var Price = prices.Of`, the function in another file or
  one for each system keep every use working, in a program and in tests as well. The review took the old definition for gone, and
  the alias itself for a use of it. Each use is now asked for itself, so a name that stays on one system only, or as something
  else, is still told, and so is a method that a type loses while an alias keeps its name. With another
  signature, a call is told where Go surely refuses it: `Price(1)` still fits `Price(x int64)`, a variable of type `int` does not.
