Fixed

- **A Playwright test gets a command that runs it, also when it takes `test` from a file of your own.** In the comment on a pull request and in
  `tests-for`, `tests/api/links.spec.ts` with `import { test } from './fixtures'` got `pnpm test`, which is vitest and never runs it. It gets
  `npx playwright test` now, started in the folder of the Playwright settings that take the file by their `testDir`, and with
  `-c playwright.api.config.ts` where these are not the ones that Playwright finds by itself.
