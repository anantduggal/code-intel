Fixed

- **The first file in a folder that a package loads is in use at once.** With `new Umzug({ migrations: { glob: "migrations/*.ts" } })` written first
  and `migrations/one.ts` added later, in a new folder, `code-intel build --incremental` called the migration dead until the next whole build.
  - Your next build builds the graph once in full.
