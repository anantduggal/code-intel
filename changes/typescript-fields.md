Added

- **The graph knows the fields of TypeScript and JavaScript code, who reads them, and who sets them to what.** Each property of a class, an interface or an
  object type, each member of an enum and each key of a validator's object (`z.object({ id: z.string() })`) is a symbol with its written type and default. A
  function that takes `till.count` has a link to it, and one that sets it has one with each line and value: `till.count = 4`, `{ count: 4 }` where a type
  is declared, `new Till(4)`, `<Item name="a" />`. Search, callers, impact and dead code do not show them. Existing graphs are rebuilt once.
