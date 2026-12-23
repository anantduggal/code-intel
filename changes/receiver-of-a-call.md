Fixed

- **`code-intel review` no longer calls a correct call broken where a class stands in an attribute or behind a `try` in another
  file.** With `kind = Till` in a class, `self.kind.add(till, 1, 2)` was reported as a call that would raise `TypeError`, since
  the class was taken for an object. The same went for `super()` in a classmethod. The review now follows a name to what it is
  bound to: in the same file, in another one, or in the body of a class.
