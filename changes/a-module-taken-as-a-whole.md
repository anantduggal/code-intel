Fixed

- **`code-intel dead` no longer calls the exports of a TypeScript or JavaScript module dead when other code takes the
  module as a whole:** `import * as schema from "./schema"` and `drizzle(db, { schema })`, `Object.values(all)`,
  `all[key]`, `{ ...all }`, `Object.values(await import("./x"))`, also through an index with `export * from`. And a
  function that is only exported by a line of its own, `export { total }`, and that no other code names is listed
  again. A member name written with an escape (`cart["t\u006ftal"]`) counts as that name.
