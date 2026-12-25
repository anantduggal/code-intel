Fixed

- **`callers` tells where a class builds one of its own.** A method of `Node` that says `Node(..)` stood among the callers from outside. Now these
  places have a heading of their own, with their lines: `In the class itself: 2 lines, 1753, 1787`. A class that only it builds says so, and not
  "no callers".
  - The command, its `--json` (`own_uses`) and the server's tool say the same. They are in no number. So the number of callers of such a class is
    smaller than before, also by the functions that stand inside its methods. `impact` has the places in its line "Inside itself", as before.
  - Told by both, too, where there was no link before: `type(self)(..)` and `self.__class__(..)` in Python, `new this(..)` and `new x.constructor(..)` in
    TypeScript. In Go only the lines that build one are told, not those that name the type; in Rust `Self { .. }`, `Self::new(..)` and every function of the
    type without `self` that gives one by value, or in a tuple, an array, `Option`, `Result`, `Box` or `Vec`.
