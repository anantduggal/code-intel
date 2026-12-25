Fixed

- **A field with the name of its type is not taken for an embedded one.** With `class Page: Item: Item`, `callers`, `impact` and `context` of
  `Page.id` answered with the users of `Item.id` and said that `Page` has it from there. Only Go embeds, and there only a field without a name
  of its own. Existing graphs are rebuilt once.
