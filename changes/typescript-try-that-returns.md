Fixed

- **A `try` that returns on every way no longer counts as one that goes on in TypeScript.** After `if (cached) { x = new B(); try { return load() } catch { return } }`,
  `x.open()` is surely a call of the class that `x` had before, for `new B()` cannot be seen there. Such a call was only a possible one of both.
  Existing graphs are rebuilt once.
