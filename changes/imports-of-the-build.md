Fixed
- **A TypeScript import of the project's own build leads to the source.** Tests that run against the build
  (`import { run } from "../dist/index.js"`) had no link to the code they test, because nobody commits `dist`. The output folder
  is read from the package's `tsconfig.json` or `package.json`. Existing graphs are rebuilt once.
