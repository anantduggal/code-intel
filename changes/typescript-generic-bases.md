Fixed

- **A TypeScript interface has the members of a generic one that it extends.** After `interface Loose extends Base<string> {}`, a call of a method and a read of
  a field that Base declares had no link; now "who calls `Base.run`?" and "who reads `Base.id`?" know it, also through several such interfaces, and where
  only a part of it is taken: `extends Omit<Base<string>, "id">`, `Pick<...>`, `Partial<...>` or a name for one. Existing graphs are rebuilt once.
