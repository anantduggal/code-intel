Fixed

- **Diff reviews skip JavaScript and TypeScript data files in test folders.** A file such as `tests/data/orders.ts` that only exports data built from literals and local constants no longer gets a test command. Named tests stay in the list. Helpers with functions also stay because a test runner can call those functions.
