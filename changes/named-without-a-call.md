Fixed

- **"Who uses this function?" names who hands it on in TypeScript.** `chunks.map(check)`, `core.save.bind(core)` and
  `const table = { check }` reference the function they name, so `callers` and `impact` reach who names it.
  Existing graphs are rebuilt once.
