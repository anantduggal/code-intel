Added

- **The graph knows the fields of TypeScript and JavaScript code, who reads them, and who sets them to what.** `code-intel callers Order.total` names each place that sets
  `total`, with the value that is written there, and each that reads it. Each property of a class, an interface or an object type, each member of an enum and each key of
  a validator's object (`z.object({ id: z.string() })`) is a symbol with its written type and default. A field is found by the type of its object: `till.count = 4`,
  `{ count: 4 }` where a type is declared, `new Till(4)`, `<Item name="a" />`, `const { count } = till`. Existing graphs are rebuilt once.
