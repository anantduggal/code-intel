Fixed

- **A function that is defined inside another is looked for only there.** When one was removed, the report said that every other thing of its
  name still uses it (`package.types` for a function `types` inside a method).
