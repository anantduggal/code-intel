Fixed

- **A TypeScript call on a value whose type has another name, or is put together from others, is linked.** Before, most of these had no link:
  - a name for a type, `type Db = Repo<Schema>`, `typeof store`, `ReturnType<typeof make>`, `Awaited`, `Partial`, `Readonly`, and `x: T` with `<T extends Entity>`;
  - `A & B`, also where only one part is known, or a condition decides the other: then the link says "possible" where nothing more can be said;
  - `A | B`: the call goes to the one that has the member, and is a possible call of each where several do;
  - what stands for `T` in a call: in `each(shops, (x) => x.save())` with `each<T extends Entity>(all: T[], run: (x: T) => void)`, `x` is a `Shop`;
  - a method whose name is written in quotes, `schema["~run"]()`, and, of several overloads, the first that takes the arguments, as TypeScript chooses it.
  A possible call of a TypeScript method has the confidence 0.6, as in Python, so what one call may run is no longer suspected of being dead.
  Existing graphs are rebuilt once.
