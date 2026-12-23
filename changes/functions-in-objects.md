Fixed
- **A TypeScript function written in an object that a variable holds is a symbol, and its calls are linked.** After
  `export const book = { seal() {...} }`, `book.seal()` in any file, `const { seal } = book`, `const f = book.seal` and `this.seal()`
  in another method of the same object lead to `book.seal`. `this.go()` in a plain function inside a class leads to
  the class's `go` only where the code gives it that `this`, as with `.bind(this)`. Existing graphs are rebuilt once.
