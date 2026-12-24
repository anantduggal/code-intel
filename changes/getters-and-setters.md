Fixed

- **A TypeScript getter runs where it is read, and a setter where it is written.** `box.size` leads to `get size()`, and so do
  `box["size"]` and `const { size } = box`, so `callers` and `impact` of a getter name who reads it. A getter that an
  abstract class declares is a symbol. A getter, a setter and a static member of one name are three symbols, not one.
  Existing graphs are rebuilt once.
