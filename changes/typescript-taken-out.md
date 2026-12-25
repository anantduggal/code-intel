Fixed

- **TypeScript and JavaScript: what a function gives is known also where the function was taken out of a value.** `const { make } = await import("./box")` and
  then `make().open()` had a link to `make` and none to `open`; so had `const make = maker.make`, `import("./box").then(({ make }) => ...)` and
  `function f({ make }: Maker)`. Existing graphs are rebuilt once.
