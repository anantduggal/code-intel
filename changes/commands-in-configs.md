Fixed

- **`code-intel dead` reads the commands in your configurations, too:** `npx vitest --reporter ./scripts/test-reporter.ts` in a workflow, `node -r
  ./src/tracing.ts dist/main.js` in `docker-compose.yml`, a target of Nx, `lint-staged`, a Taskfile. A file that only such a command names was
  confirmed dead. It is possibly dead now, and the reason names the file and the line. `cd packages/x &&`, `working-directory:` and `build: ./api`
  are followed.
