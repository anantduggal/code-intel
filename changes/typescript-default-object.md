Fixed

- **A function that a TypeScript or JavaScript file hands out in `export default { rawQuery, parse }` has its callers.** After `import db from "./db"`, `db.rawQuery(...)` and
  `const { rawQuery } = db; rawQuery(...)` are linked to it, also through another file that passes `db` on. Before, "who calls `rawQuery`?" named none of them, where the same
  object behind `export const db = { ... }` had its callers. Existing graphs are rebuilt once.
