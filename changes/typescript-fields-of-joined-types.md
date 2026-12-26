Fixed

- **TypeScript: who reads a field is known also where its type is a part of another one.** With `type Text = Base & Readonly<{ kind: "text" }>` and
  `type Label = { box: string } & Text`, `label.kind` had no link to the field, nor had `item.id` of `type Ordered<T> = T & { index: string }`, `item: Ordered<Item>`.
  A field that each value of a type has is certain, one of several is possible, and what `Omit` or `Pick` leaves out is no use any more. Existing graphs are rebuilt once.
